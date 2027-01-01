from telethon import TelegramClient, events
from telethon.tl.types import PeerUser
from telethon.errors import SessionPasswordNeededError, PhoneCodeInvalidError, PhoneCodeExpiredError
import asyncio
import json
import os
from datetime import datetime
import threading
import time
import re
import urllib.request
import urllib.error
import base64
from telethon.tl import functions

# ==================== 配置 ====================
# 敏感信息一律从环境变量读取（本地可写入 .env 或直接 export，切勿提交到仓库）
def _env_int(name, default=0):
    try:
        return int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


API_ID = _env_int('TG_API_ID', 0)
API_HASH = os.environ.get('TG_API_HASH', '')
CONFIG_FILE = 'accounts_config.json'
CHECKIN_FILE = 'checkin_targets.json'

# ==================== 人机验证关键词防火墙 ====================
# 目的：只把"确实是验证题"的消息交给 AI，避免无关消息误消耗 AI 额度。
# 判定顺序：
#   1) 反向关键词命中 → 直接拒绝（宣传文案/成功提示误含"验证"二字）
#   2) 正向关键词命中 → 认定为验证题，交给 AI 判定
#   3) 两者都不命中 → 拒绝
# 可用环境变量覆盖（逗号或换行分隔）：
#   FIREWALL_VERIFY_KEYWORDS / FIREWALL_DENY_KEYWORDS

# 正向：出现任一即视为验证题候选
VERIFY_TRIGGER_KEYWORDS = (
    '验证', '请回答', '请选择', '请点击', '找不同', '序号',
    '哪个是', '哪一个', '正确答案', '滑动验证', '人机',
)

# 反向：出现即判定为非验证消息（宣传/已成功/无需验证）
VERIFY_DENY_KEYWORDS = (
    '严格验证', '无需验证', '不需要验证', '今日已配给', '今日已领取',
    '一键分享', '独家算法', '远超同行', '邀请好友', '已签到成功',
    # AI Agent 机器人在被误当成验证题后反复回这类话，必须挡在入站
    '重新发送验证消息', '重新发送验证', '请重新发送验证',
)


def _env_keywords(name, default):
    """从环境变量读取关键词表，兼容逗号与换行分隔；为空时用默认值。"""
    raw = os.environ.get(name, '')
    if not raw.strip():
        return tuple(default)
    items = re.split(r'[,\n]', raw)
    return tuple(x.strip() for x in items if x.strip())


def answer_firewall(text):
    """出站防火墙：校验 AI 产出的验证答案是否安全可发。

    验证答案的正常形态非常有限：数字、序号、单个词语、短语（如"第三个"）。
    出现以下情况一律拦下：
      - 过长（> 40 字）——正常答案绝不会这么长
      - 含换行——可能被拼成多条消息
      - 含链接/URL——防止被诱导发送钓鱼链接
      - 命中反向关键词——防止把宣传话术发进对话
    环境变量 FIREWALL_MAX_ANSWER_LEN 可调整长度上限。
    """
    if not text:
        return False, '空答案'
    try:
        max_len = int(os.environ.get('FIREWALL_MAX_ANSWER_LEN', '40'))
    except (TypeError, ValueError):
        max_len = 40

    if len(text) > max_len:
        return False, f'答案过长({len(text)}>{max_len})'
    if '\n' in text:
        return False, '答案含换行'
    if re.search(r'(https?://|www\.|t\.me/)', text, re.I):
        return False, '答案含链接'

    denies = _env_keywords('FIREWALL_DENY_KEYWORDS', VERIFY_DENY_KEYWORDS)
    deny_hits = [kw for kw in denies if kw in text]
    if deny_hits:
        return False, f'命中反向关键词 {deny_hits}'
    return True, '通过'


def verify_firewall(text):
    """关键词防火墙：判断一条消息是否应进入 AI 验证流程。

    返回 (passed: bool, reason: str)
    passed=True  表示命中正向关键词且无反向命中，应交给 AI。
    """
    if not text:
        return False, '空消息'
    triggers = _env_keywords('FIREWALL_VERIFY_KEYWORDS', VERIFY_TRIGGER_KEYWORDS)
    denies = _env_keywords('FIREWALL_DENY_KEYWORDS', VERIFY_DENY_KEYWORDS)

    deny_hits = [kw for kw in denies if kw in text]
    if deny_hits:
        return False, f'命中反向关键词 {deny_hits}'

    trigger_hits = [kw for kw in triggers if kw in text]
    if not trigger_hits:
        return False, '未命中正向关键词'

    # 兼容原有规则："严格验证"且无"人机"字样 → 宣传语
    if '严格验证' in text and '人机' not in text:
        return False, '疑似宣传文案（严格验证且无人机字样）'

    return True, f'命中正向关键词 {trigger_hits}'


# 人机验证题一定是「点按钮」作答：消息里必须有内联回调按钮。
# 纯文本（或完全无按钮）的回复即使带“验证”字样也不是验证题——例如 YIYAAI
# 这类 AI Agent 机器人（@yiya1337bot）的普通回复同样含“验证”二字，
# 交给 AI 会让 AI 往对话里回自由文本、触发对方 LLM 多轮计费，白烧积分。
VERIFY_REQUIRE_CALLBACK_BUTTON = (
    os.environ.get('VERIFY_REQUIRE_CALLBACK_BUTTON', '1').strip().lower()
    not in ('0', 'false', 'no', 'off')
)


def has_callback_button(btns):
    """验证题候选消息必须至少带一个内联回调按钮（KeyboardButtonCallback）。

    btns 可以是 serialize_msg 产出的 dict 列表，也可以是 Telethon 按钮对象列表。
    """
    for b in btns or []:
        if isinstance(b, dict):
            if b.get('callback'):
                return True
        elif getattr(b, 'callback', False):
            return True
    return False

# ==================== AI 人机验证配置 ====================
# 当签到机器人返回无法直接解析的验证（如"找不同"）时，调用 AI 判断要点哪个按钮
AI_VERIFY_ENABLED = True
AI_VERIFY_URL = os.environ.get('AI_VERIFY_URL', 'https://mh.tgshop-t.cc.cd/v1/chat/completions')
AI_VERIFY_KEY = os.environ.get('AI_API_KEY', '')
AI_VERIFY_MODEL = os.environ.get('AI_VERIFY_MODEL', 'DeepSeek-V4.1-Flash')
AI_VERIFY_TIMEOUT = 60  # 秒（图片型验证需要更长时间）
# ======================================================

# 自动签到状态
auto_checkin_running = False
auto_checkin_thread = None

# 防火墙运行统计（每次签到结束时打印汇总）
firewall_stats = {'blocked_in': 0, 'blocked_out': 0, 'passed': 0}


def firewall_reset_stats():
    firewall_stats['blocked_in'] = 0
    firewall_stats['blocked_out'] = 0
    firewall_stats['passed'] = 0


def firewall_print_stats():
    total = firewall_stats['blocked_in'] + firewall_stats['blocked_out'] + firewall_stats['passed']
    if total == 0:
        print('🛡️ 防火墙统计: 本轮未检测到任何候选验证消息')
        return
    print(
        f"🛡️ 防火墙统计: 共评估 {total} 条 | "
        f"放行 {firewall_stats['passed']} | "
        f"入站拦截 {firewall_stats['blocked_in']} | "
        f"出站拦截 {firewall_stats['blocked_out']}"
    )

def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def save_config(config):
    try:
        with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
            json.dump(config, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f'保存配置失败: {e}')

def load_checkin_targets():
    if os.path.exists(CHECKIN_FILE):
        try:
            with open(CHECKIN_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return []
    return []

def save_checkin_targets(targets):
    try:
        with open(CHECKIN_FILE, 'w', encoding='utf-8') as f:
            json.dump(targets, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f'保存签到目标失败: {e}')

def restore_sessions_from_env():
    """从环境变量还原本地 .session 文件（用于 GitHub Actions 等无本地凭证的环境）。

    约定环境变量名：SESSION_<账号名>，值为 StringSession 字符串。
    例如 SESSION_四惠东 / SESSION_新星焉。已存在 .session 文件时不覆盖。
    """
    restored = []
    for key, value in os.environ.items():
        if not key.startswith('SESSION_') or not value.strip():
            continue
        name = key[len('SESSION_'):].strip()
        if not name:
            continue
        path = f'{name}.session'
        if os.path.exists(path):
            continue
        try:
            from telethon.sessions import StringSession, SQLiteSession
            src = StringSession(value.strip())
            dst = SQLiteSession(path)
            dst.set_dc(src.dc_id, src.server_address, src.port)
            dst.auth_key = src.auth_key
            dst.save()
            dst.close()
            restored.append(name)
        except Exception as e:
            print(f'⚠️ 还原账号 {name} 失败: {e}')
    if restored:
        print(f'🔑 已从环境变量还原 {len(restored)} 个账号: {", ".join(restored)}')
    return restored


def restore_targets_from_env():
    """从环境变量还原签到目标列表（用于 GitHub Actions 等仓库内不放目标文件的环境）。

    约定环境变量名：CHECKIN_TARGETS，值为 JSON 数组（与 checkin_targets.json 同构）。
    已存在 checkin_targets.json 时不覆盖，避免踩掉本地维护的版本。
    """
    raw = os.environ.get('CHECKIN_TARGETS', '').strip()
    if not raw:
        return []
    if os.path.exists(CHECKIN_FILE):
        return []
    try:
        data = json.loads(raw)
        if not isinstance(data, list):
            raise ValueError('CHECKIN_TARGETS must be a JSON array')
        with open(CHECKIN_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f'\U0001f511 已从环境变量还原 {len(data)} 个签到目标')
        return data
    except Exception as e:
        print(f'\u26a0\ufe0f 还原签到目标失败: {e}')
        return []


def get_sessions():
    try:
        return sorted([f[:-8] for f in os.listdir('.') if f.endswith('.session') and os.path.isfile(f)])
    except Exception:
        return []

async def resolve_entity(client, uid, verbose=True):
    """解析签到目标实体，带 iter_dialogs 兜底。

    顺序：
    1. get_entity(数字ID/用户名) —— 依赖本地 session 缓存的 access_hash；
    2. 失败则 iter_dialogs 扫描对话列表（账号与目标建立过会话即可从服务器拉到，
       适用于"App 里建了会话但本地 session 未缓存 access_hash"的目标）。
    返回实体对象或 None。
    """
    try:
        if isinstance(uid, int):
            return await client.get_entity(uid)
        uid_int = int(uid) if str(uid).lstrip('-').isdigit() else uid
        return await client.get_entity(uid_int)
    except Exception:
        pass
    # 兜底：扫描对话列表（最多 1000 个，防止太慢）
    target_id = int(uid) if isinstance(uid, str) and uid.lstrip('-').isdigit() else uid
    username = str(uid).lstrip('@') if isinstance(uid, str) else None
    try:
        async for dlg in client.iter_dialogs(limit=1000):
            ent = dlg.entity
            ent_id = getattr(ent, 'id', None)
            ent_username = getattr(ent, 'username', '') or ''
            if (target_id is not None and ent_id == target_id) or \
               (username and ent_username.lower() == username.lower()):
                if verbose:
                    print(f"  🔍 [resolve] 对话列表找到实体: type={type(ent).__name__} id={ent_id}")
                return ent
    except Exception as e:
        print(f"  ⚠️ [resolve] 扫描对话列表失败: {e}")
    return None

def show_main_menu():
    """显示主菜单"""
    global auto_checkin_running
    print("\n" + "="*60)
    print("                 Telegram 多账号管理器")
    print("="*60)
    print("  1. 查看账号列表")
    print("  2. 登录新账号")
    print("  3. 修改账号备注")
    print("  4. 删除账号")
    print("  5. 签到管理")
    print("  6. 执行一键签到")
    auto_status = "✅ 运行中" if auto_checkin_running else "⭕ 已停止"
    print(f"  7. 自动签到管理 [{auto_status}]")
    print("  0. 退出程序")
    print("="*60)

def show_checkin_menu():
    """显示签到管理菜单"""
    print("\n" + "="*60)
    print("                    签到管理")
    print("="*60)
    print("  1. 查看签到目标列表")
    print("  2. 添加签到目标")
    print("  3. 编辑签到目标")
    print("  4. 删除签到目标")
    print("  5. 执行一键签到")
    print("  0. 返回主菜单")
    print("="*60)

def view_accounts():
    """查看账号列表"""
    config = load_config()
    sessions = get_sessions()
    
    if not sessions:
        print("\n暂无账号，请先登录新账号")
        return
    
    print("\n" + "="*60)
    print("账号列表:")
    print("-"*60)
    for i, session in enumerate(sessions, 1):
        remark = config.get(session, {}).get('remark', session)
        print(f"  {i}. {remark}")
        print(f"     Session: {session}")
        print("-"*60)

async def login_account():
    """登录新账号"""
    print("\n--- 登录新账号 ---")
    session = input("请输入 session 名称（英文/数字）: ").strip()
    if not session:
        print("❌ Session 名称不能为空")
        return
    
    if os.path.exists(f"{session}.session"):
        print("❌ 该 session 已存在")
        return
    
    remark = input("请输入备注名称（可选，直接回车跳过）: ").strip()
    phone = input("请输入手机号（带国家代码，如 +8613800000000）: ").strip()
    
    if not phone:
        print("❌ 手机号不能为空")
        return
    
    try:
        client = TelegramClient(session, API_ID, API_HASH)
        await client.connect()
        
        print("📤 正在发送验证码...")
        await client.send_code_request(phone)
        
        code = input("请输入收到的验证码: ").strip()
        
        try:
            await client.sign_in(phone, code)
            print("✅ 登录成功！")
            
            # 保存备注
            config = load_config()
            if session not in config:
                config[session] = {}
            config[session]['remark'] = remark or session
            config[session]['phone'] = phone
            save_config(config)
            
        except SessionPasswordNeededError:
            password = input("此账号开启了两步验证，请输入密码: ").strip()
            await client.sign_in(password=password)
            print("✅ 登录成功！")
            
            # 保存备注
            config = load_config()
            if session not in config:
                config[session] = {}
            config[session]['remark'] = remark or session
            config[session]['phone'] = phone
            save_config(config)
        
        await client.disconnect()
        
    except PhoneCodeInvalidError:
        print("❌ 验证码错误")
    except PhoneCodeExpiredError:
        print("❌ 验证码已过期")
    except Exception as e:
        print(f"❌ 登录失败: {e}")

def edit_remark():
    """修改备注"""
    sessions = get_sessions()
    if not sessions:
        print("\n❌ 暂无可用账号")
        return
    
    config = load_config()
    print("\n可用账号:")
    for i, session in enumerate(sessions, 1):
        remark = config.get(session, {}).get('remark', session)
        print(f"  {i}. {remark} ({session})")
    
    choice = input("\n请输入要修改备注的账号编号（直接回车取消）: ").strip()
    if not choice:
        return
    
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(sessions):
            session = sessions[idx]
            new_remark = input("请输入新的备注名称: ").strip()
            if new_remark:
                if session not in config:
                    config[session] = {}
                config[session]['remark'] = new_remark
                save_config(config)
                print(f"✅ 备注已更新为: {new_remark}")
            else:
                print("❌ 备注不能为空")
        else:
            print("❌ 无效的编号")
    except ValueError:
        print("❌ 请输入有效的数字")

def delete_account():
    """删除账号"""
    sessions = get_sessions()
    if not sessions:
        print("\n❌ 暂无可用账号")
        return
    
    config = load_config()
    print("\n可用账号:")
    for i, session in enumerate(sessions, 1):
        remark = config.get(session, {}).get('remark', session)
        print(f"  {i}. {remark} ({session})")
    
    choice = input("\n请输入要删除的账号编号（直接回车取消）: ").strip()
    if not choice:
        return
    
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(sessions):
            session = sessions[idx]
            remark = config.get(session, {}).get('remark', session)
            
            # 三次确认
            confirm1 = input(f"\n⚠️  确定要删除账号 '{remark}' 吗？(yes/no): ").strip().lower()
            if confirm1 != 'yes':
                print("已取消")
                return
            
            confirm2 = input(f"⚠️  此操作将永久删除该账号的登录凭证！确认继续？(yes/no): ").strip().lower()
            if confirm2 != 'yes':
                print("已取消")
                return
            
            confirm3 = input(f"⚠️  最后确认：真的要删除吗？删除后无法恢复！(yes/no): ").strip().lower()
            if confirm3 != 'yes':
                print("已取消")
                return
            
            # 执行删除
            try:
                session_file = f"{session}.session"
                journal_file = f"{session}.session-journal"
                
                if os.path.exists(session_file):
                    os.remove(session_file)
                if os.path.exists(journal_file):
                    os.remove(journal_file)
                
                if session in config:
                    del config[session]
                    save_config(config)
                
                print(f"✅ 账号 '{remark}' 已删除")
            except Exception as e:
                print(f"❌ 删除失败: {e}")
        else:
            print("❌ 无效的编号")
    except ValueError:
        print("❌ 请输入有效的数字")

def view_checkin_targets():
    """查看签到目标"""
    targets = load_checkin_targets()
    if not targets:
        print("\n暂无签到目标")
        return
    
    print("\n" + "="*60)
    print("签到目标列表:")
    print("-"*60)
    for i, target in enumerate(targets, 1):
        print(f"  {i}. 命令: {target['cmd']}")
        scope = f"（仅限账号 {target['sessions']}）" if target.get('sessions') else "（全部账号）"
        print(f"     ID: {target['uid']} {scope}")
        print("-"*60)

def add_checkin_target():
    """添加签到目标"""
    print("\n--- 添加签到目标 ---")
    uid = input("请输入目标 ID 或用户名（数字ID 或 @username）: ").strip()
    if not uid:
        print("❌ 目标不能为空")
        return
    
    # 移除开头的@符号（如果有）
    if uid.startswith('@'):
        uid = uid[1:]
    
    cmd = input("请输入发送内容（如 /checkin 或 /qd）: ").strip()
    if not cmd:
        print("❌ 发送内容不能为空")
        return
    
    targets = load_checkin_targets()
    targets.append({'uid': uid, 'cmd': cmd})
    save_checkin_targets(targets)
    print(f"✅ 已添加签到目标: {cmd} → {uid}")

def edit_checkin_target():
    """编辑签到目标"""
    targets = load_checkin_targets()
    if not targets:
        print("\n❌ 暂无签到目标")
        return
    
    print("\n签到目标:")
    for i, target in enumerate(targets, 1):
        print(f"  {i}. {target['cmd']} → {target['uid']}")
    
    choice = input("\n请输入要编辑的目标编号（直接回车取消）: ").strip()
    if not choice:
        return
    
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(targets):
            uid = input("请输入新的 ID 或用户名（直接回车保持不变）: ").strip()
            cmd = input("请输入新的命令（直接回车保持不变）: ").strip()
            
            if uid:
                # 移除开头的@符号（如果有）
                if uid.startswith('@'):
                    uid = uid[1:]
                targets[idx]['uid'] = uid
            
            if cmd:
                targets[idx]['cmd'] = cmd
            
            save_checkin_targets(targets)
            print("✅ 已更新")
        else:
            print("❌ 无效的编号")
    except ValueError:
        print("❌ 请输入有效的数字")

def delete_checkin_target():
    """删除签到目标"""
    targets = load_checkin_targets()
    if not targets:
        print("\n❌ 暂无签到目标")
        return
    
    print("\n签到目标:")
    for i, target in enumerate(targets, 1):
        print(f"  {i}. {target['cmd']} → {target['uid']}")
    
    choice = input("\n请输入要删除的目标编号（直接回车取消）: ").strip()
    if not choice:
        return
    
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(targets):
            target = targets[idx]
            confirm = input(f"确定删除 '{target['cmd']}' → {target['uid']}？(yes/no): ").strip().lower()
            if confirm == 'yes':
                targets.pop(idx)
                save_checkin_targets(targets)
                print("✅ 已删除")
            else:
                print("已取消")
        else:
            print("❌ 无效的编号")
    except ValueError:
        print("❌ 请输入有效的数字")

def ai_ask_verification(msg, image_b64=None):
    """把验证消息的完整 JSON 发给 AI，让 AI 返回验证方法。
    返回结构：{"action": "click", "text": "<按钮文字>"} 或 {"action": "reply", "text": "<回答文本>"}
    解析失败或 AI 不可用时返回 None

    参数 image_b64: 若验证消息含图片，传入图片的 base64 编码字符串，
    将以多模态方式请求 AI（text+image_url），使 AI 能"看图答题"。
    """
    if not AI_VERIFY_ENABLED:
        return None
    prompt = (
        '你是 Telegram 签到机器人的人机验证助手。下面是一条机器人发来的人机验证消息的 JSON，'
        '包含文本内容、按钮列表（每个按钮有 text、data_b64、type、callback 字段）。\n'
        '请分析这是一道什么类型的验证题，并给出正确的通过方法：\n'
        '【核心规则】\n'
        '1. 只要按钮的 callback 为 true（内联回调按钮 KeyboardButtonCallback，type 以 Callback 结尾'
        ' 或 data_b64 不为 null），你必须使用 action="click"，text 填正确按钮的原文文字。'
        '即使是算术题（如"40+14=?"按钮为69/74/54/38），也要 click 正确的选项按钮，'
        '绝对不要用 reply 发送数字文本——机器人不认打字，只认按钮点击。\n'
        '2. 只有当所有按钮的 callback 都为 false（纯键盘按钮 KeyboardButton，无回调能力）时，'
        '才可以用 action="reply" 直接发送答案文本。\n'
        '3. 找不同/指定水果类：click 正确按钮文字。\n'
        '4. 频道加入类（"请先加入频道...点我检测"）：click 检测按钮文字。\n'
        '5. 图片选择类（"哪个序号代表XX？"）：看图片找出正确答案，click 对应序号按钮文字。\n'
        '6. 按钮列表中每项含 idx 序号（从0开始）。若多个按钮文字相同（例如多个 ⭐），'
        '必须在 JSON 中额外返回 "index" 字段指定要点第几个按钮的 idx，例如 {"action":"click","index":3,"text":"⭐"}。\n'
        '要求：只输出一个合法的 JSON 对象 {"action":"click或reply","text":"...","index":0}（index 可选），不要任何解释。\n'
        f'验证消息 JSON：\n{msg}\n'
        '你的回答（仅 JSON）：'
    )
    try:
        if image_b64:
            # 多模态请求：文本 + 图片
            content = [
                {'type': 'text', 'text': prompt},
                {'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{image_b64}'}}
            ]
            payload = {
                'model': AI_VERIFY_MODEL,
                'messages': [{'role': 'user', 'content': content}],
                'temperature': 0,
                'max_tokens': 80,
            }
        else:
            payload = {
                'model': AI_VERIFY_MODEL,
                'messages': [{'role': 'user', 'content': prompt}],
                'temperature': 0,
                'max_tokens': 80,
            }
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            AI_VERIFY_URL, data=body,
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer ' + AI_VERIFY_KEY,
                     # 部分网关（Cloudflare 等）直接拦截 Python-urllib 默认 UA，
                     # 这里显式伪装成 curl，避免 403。
                     'User-Agent': 'curl/8.0'})
        with urllib.request.urlopen(req, timeout=AI_VERIFY_TIMEOUT) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        answer = data.get('choices', [{}])[0].get('message', {}).get('content', '').strip()
        print(f"  🤖 AI 原始返回: {answer!r}")
        # 提取 JSON 片段
        m = re.search(r'\{.*\}', answer, re.S)
        if not m:
            return None
        obj = json.loads(m.group(0))
        action = str(obj.get('action', '')).strip().lower()
        text = str(obj.get('text', '')).strip()
        if action in ('click', 'reply') and text:
            # ---- 出站防火墙：AI 给出的答案也要过一遍，防止把异常文本发进对话 ----
            ok, reason = answer_firewall(text)
            if not ok:
                firewall_stats['blocked_out'] += 1
                print(f"  🛡️ 出站拦截: {reason} | 内容: {text[:40]!r}")
                return None
            ret = {'action': action, 'text': text}
            idx = obj.get('index')
            if isinstance(idx, int) and not isinstance(idx, bool):
                ret['index'] = idx
            return ret
        return None
    except Exception as e:
        print(f"  ⚠️ AI 调用失败: {e}")
        return None

CB_FAIL_HINT_KEYWORDS = (
    '未加入', '失败', '错误', '不正确', '答错', '再试', '重试',
    '不对', '未通过', '无效', '过期',
)


async def click_button(client, peer, msg, btn, remark=''):
    """点击验证按钮，返回 (ok: bool, hint: str)。

    关键修复：
    - 回调请求不抛异常 ≠ 验证通过：若回调返回 message 含"未加入/失败/错误"等提示，
      返回 ok=False 并带上 hint，避免上层误报"人机验证处理完成"。
    - Url / SwitchInline / Buy 等按钮不是验证回调，不触发 GetBotCallbackAnswerRequest。
    """
    try:
        btn_text = getattr(btn, 'text', '') or ''
        btype = type(btn).__name__
        data = getattr(btn, 'data', None)

        if any(x in btype for x in ('Url', 'Switch', 'Buy', 'Game')):
            print(f"  ⚠️ [{remark}] 按钮类型 {btype} 非验证回调，跳过点击")
            return False, ''

        is_callback = ('Callback' in btype or btype == 'KeyboardInlineButton') or (data is not None)

        if is_callback:
            print(f"  🕹️ [{remark}] 点击内联回调按钮({btype}): {btn_text}")
            result = await client(functions.messages.GetBotCallbackAnswerRequest(
                peer=peer,
                msg_id=msg.id,
                data=data,
            ))
            hint = getattr(result, 'message', None) or ''
            if result:
                print(f"  ✅ [{remark}] 回调已触发: {hint}")
            if hint and any(k in hint for k in CB_FAIL_HINT_KEYWORDS):
                print(f"  ⚠️ [{remark}] 回调提示验证未通过: {hint}")
                return False, hint
            return True, hint

        if btn_text and btype == 'KeyboardButton':
            await client.send_message(peer, btn_text)
            print(f"  🖱️ [{remark}] 点击普通按钮(发送): {btn_text}")
            return True, ''
        print(f"  ⚠️ [{remark}] 按钮类型 {btype} 不支持点击")
        return False, ''
    except Exception as e:
        print(f"  ⚠️ [{remark}] 点击按钮失败: {e}")
        return False, ''


async def try_join_channels(client, text, remark=''):
    """回调提示"未加入频道"时，尝试自动加入消息中提到的公开频道（@username / t.me/username）。"""
    candidates = set(re.findall(r't\.me/([A-Za-z0-9_]{4,})', text or ''))
    candidates |= set(re.findall(r'@([A-Za-z0-9_]{4,})', text or ''))
    joined = False
    for name in sorted(candidates):
        if name.lower().endswith('bot'):
            continue
        try:
            await client(functions.channels.JoinChannelRequest(name))
            print(f"  📢 [{remark}] 已自动加入公开频道: @{name}")
            joined = True
        except Exception as e:
            err = str(e)
            if 'USER_ALREADY_PARTICIPANT' in err:
                joined = True
            else:
                print(f"  ℹ️ [{remark}] 加入 @{name} 未成功（跳过）: {err[:60]}")
    return joined


# 检测签到成功的关键词（仅用于"没有验证消息"时判断是否已签到成功）
VERIFY_SUCCESS_KEYWORDS = ('签到成功', '已签到', '打卡成功', '签到完成', '今日签到', '签到记录')


async def handle_verification(client, peer, remark='', resend_cmd=None, max_attempts=6,
                              wait_secs=3, min_msg_id=None, since_ts=None):
    """轮询处理人机验证。

    修复点：
    - 回调返回失败提示（如未加入频道）不再误判为验证完成，并尝试自动加频道后重试一次；
    - AI 单次调用失败不再直接 break 放弃整题（同一题最多尝试 2 次）；
    - 同名按钮优先按 AI 返回的 index（按钮序号）定位；
    - 除 msg.id > min_msg_id 外，兼容机器人"编辑旧消息弹验证"（edit_date 晚于发送时间也处理）。
    """
    entity = peer
    try:
        if isinstance(peer, str) or isinstance(peer, int):
            ent = await resolve_entity(client, peer)
            if ent is not None:
                entity = ent
    except Exception as e:
        print(f"  ⚠️ [{remark}] 解析签到目标实体失败: {e}，仍尝试直接使用原 ID")
        entity = peer

    acted_any = False
    no_verify_rounds = 0
    processed_msg_ids = set()
    ai_fail_counts = {}
    # 一次 handle_verification 里最多允许往对话里回 2 条自由文本（AI 答题）。
    # 防止再出现「脚本回复 → 机器人再回含『验证』的文本 → 脚本再回复」的
    # 死循环把对方 LLM 计费刷爆（2026-12-27 ~ 2027-01-01 共白烧约 41 积分）。
    reply_budget = 2

    def is_real_verify_text(text):
        if text and any(k in text for k in VERIFY_SUCCESS_KEYWORDS):
            return False
        passed, reason = verify_firewall(text)
        if passed:
            firewall_stats['passed'] += 1
        else:
            firewall_stats['blocked_in'] += 1
            print(f"  🛡️ [{remark}] 入站拦截: {reason} | 文本: {text[:40]!r}")
        return passed

    def serialize_msg(msg):
        info = {'text': msg.text or ''}
        photo = getattr(msg, 'photo', None)
        info['has_photo'] = photo is not None
        markup = getattr(msg, 'reply_markup', None)
        btns = []
        if markup:
            for row in markup.rows:
                for b in row.buttons:
                    bd = getattr(b, 'data', None)
                    btype = type(b).__name__
                    is_callback = ('Callback' in btype or 'Inline' in btype) or (bd is not None)
                    btns.append({
                        'idx': len(btns),
                        'text': getattr(b, 'text', ''),
                        'data_b64': base64.b64encode(bd).decode() if bd else None,
                        'type': btype,
                        'callback': is_callback,
                    })
        info['buttons'] = btns
        return json.dumps(info, ensure_ascii=False), btns, photo is not None

    for attempt in range(1, max_attempts + 1):
        await asyncio.sleep(2 if attempt == 1 else wait_secs)

        verify_msg = None
        verify_json = None
        verify_btns = []
        verify_has_photo = False
        latest_text = ''

        async for msg in client.iter_messages(entity, limit=12):
            # 没有基线 id 时（例如历史遗留调用）只按时间窗口判断，
            # 绝不把「min_msg_id=None」当成「所有消息都是新的」
            if min_msg_id is not None:
                is_new = msg.id > min_msg_id
            else:
                is_new = False
            if not is_new and since_ts is not None:
                # 兼容编辑旧消息触发验证的情况
                dt = getattr(msg, 'edit_date', None) or getattr(msg, 'date', None)
                if dt is not None and dt.timestamp() >= since_ts - 15:
                    is_new = True
            if not is_new:
                continue

            text = msg.text or ''
            if not text:
                continue
            if not latest_text:
                latest_text = text

            if msg.id in processed_msg_ids:
                continue
            if not is_real_verify_text(text):
                continue
            v_json, v_btns, v_photo = serialize_msg(msg)
            if VERIFY_REQUIRE_CALLBACK_BUTTON and not has_callback_button(v_btns):
                # 无回调按钮 → 不是人机验证题（AI Agent 机器人的普通回复）
                firewall_stats['blocked_in'] += 1
                print(f"  🛡️ [{remark}] 入站拦截: 无回调按钮（非验证题，不交 AI） | 文本: {text[:40]!r}")
                continue
            verify_msg = msg
            verify_json, verify_btns, verify_has_photo = v_json, v_btns, v_photo
            break

        if verify_msg is not None:
            no_verify_rounds = 0
            print(f"  🔍 [{remark}] 检测到验证消息(id={verify_msg.id})，交给 AI 判定验证方法...")
            print(f"     消息JSON: {verify_json}")

            image_b64 = None
            if verify_has_photo:
                try:
                    print(f"  📸 [{remark}] 验证消息含图片，正在下载...")
                    buf = await client.download_media(verify_msg, file=bytes)
                    if buf:
                        image_b64 = base64.b64encode(buf).decode()
                        print(f"  📸 [{remark}] 图片下载成功，大小={len(buf)} bytes")
                except Exception as e:
                    print(f"  ⚠️ [{remark}] 下载验证图片失败: {e}")

            act = ai_ask_verification(verify_json, image_b64=image_b64)
            if not act:
                cnt = ai_fail_counts.get(verify_msg.id, 0) + 1
                ai_fail_counts[verify_msg.id] = cnt
                print(f"  ⚠️ [{remark}] AI 未能判定验证方法（第 {cnt} 次），不直接放弃，稍后重试")
                if cnt >= 2 or attempt >= max_attempts:
                    processed_msg_ids.add(verify_msg.id)
                continue

            processed_msg_ids.add(verify_msg.id)
            action = act['action']
            value = act['text']

            if action == 'reply':
                for b in verify_btns:
                    if b.get('text') == value and b.get('callback'):
                        print(f"  ⚠️ [{remark}] AI 返回 reply:{value!r} 但匹配到回调按钮，强制改为 click")
                        action = 'click'
                        break

            success = False
            hint = ''
            if action == 'click':
                markup = getattr(verify_msg, 'reply_markup', None)
                flat = [b for row in markup.rows for b in row.buttons] if markup else []
                hit = None
                idx = act.get('index')
                if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(flat):
                    hit = flat[idx]
                    if getattr(hit, 'text', '') != value:
                        print(f"  ℹ️ [{remark}] 按 AI 指定序号 idx={idx} 选择按钮（文字 {getattr(hit, 'text', '')!r}）")
                if hit is None:
                    hit = next((b for b in flat if getattr(b, 'text', '') == value), None)

                if hit is None:
                    print(f"  ⚠️ [{remark}] AI 指定按钮 {value!r} 不在候选按钮中")
                else:
                    ok, hint = await click_button(client, entity, verify_msg, hit, remark)
                    if not ok and hint and '未加入' in hint:
                        all_txt = (verify_msg.text or '') + ' ' + ' '.join(b.get('text', '') for b in verify_btns)
                        if await try_join_channels(client, all_txt, remark):
                            await asyncio.sleep(1.5)
                            ok, hint = await click_button(client, entity, verify_msg, hit, remark)
                    success = ok
            elif action == 'reply':
                if reply_budget <= 0:
                    print(f"  🛑 [{remark}] 本轮自由文本回复额度已用尽，放弃该题（防刷积分死循环）")
                    processed_msg_ids.add(verify_msg.id)
                    continue
                reply_budget -= 1
                try:
                    await client.send_message(entity, value)
                    print(f"  💬 [{remark}] 发送验证答案: {value}（剩 {reply_budget} 条额度）")
                    success = True
                except Exception as e:
                    print(f"  ⚠️ [{remark}] 发送验证答案失败: {e}")
            else:
                print(f"  ❌ [{remark}] AI 返回未知动作: {action!r}")

            if success:
                acted_any = True
                continue

            print(f"  ⚠️ [{remark}] 本轮验证动作未生效（hint={hint!r}），继续观察后续回复")
            continue

        # ---- 无新验证消息（或全部已处理过） ----
        no_verify_rounds += 1
        if latest_text and any(k in latest_text for k in VERIFY_SUCCESS_KEYWORDS):
            print(f"  ✅ [{remark}] 检测到签到成功消息: {latest_text[:30]}")
            break

        limit = 2 if acted_any else 3
        if no_verify_rounds >= limit:
            if acted_any:
                print(f"  ✅ [{remark}] 人机验证处理完成（已执行动作且无新验证）")
            else:
                print(f"  ℹ️ [{remark}] 未发现人机验证消息（可能无需验证或已签到成功）")
            break
        print(f"  ⏳ [{remark}] 等待机器人回复验证消息（第 {attempt}/{max_attempts} 轮）...")
    return acted_any


async def do_checkin():
    """执行签到，返回统计字典（供入口判断是否全部失败）。"""
    stats = {
        'accounts_total': 0, 'sent_ok': 0, 'sent_fail': 0,
        'skipped': 0, 'handled_verify': 0, 'unauthorized': 0,
    }
    targets = load_checkin_targets()
    if not targets:
        print("\n❌ 请先添加签到目标")
        return stats

    sessions = get_sessions()
    if not sessions:
        print("\n❌ 暂无可用账号")
        return stats

    stats['accounts_total'] = len(sessions)
    config = load_config()
    current_time = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    print(f"\n[{current_time}] 开始执行签到...")
    firewall_reset_stats()
    print("="*60)

    for session in sessions:
        remark = config.get(session, {}).get('remark', session)
        client = TelegramClient(session, API_ID, API_HASH)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                print(f"⚠️  [{remark}] 未授权，跳过")
                stats['unauthorized'] += 1
                await client.disconnect()
                continue

            print(f"\n📱 [{remark}] 开始签到...")
            sent_targets = []
            for target in targets:
                try:
                    uid_raw = str(target['uid']).strip()
                    uid_clean = uid_raw.lstrip('@')
                    cmd = target['cmd']

                    allowed = target.get('sessions')
                    if allowed and session not in allowed:
                        print(f"  ⏭️ 跳过 {cmd} → {uid_clean}（仅限账号 {allowed}）")
                        stats['skipped'] += 1
                        continue

                    sent_peer = None
                    base_id = None
                    sent_ts = None
                    try:
                        if uid_clean.lstrip('-').isdigit():
                            uid = int(uid_clean)
                            try:
                                last = await client.get_messages(uid, limit=1)
                                if last:
                                    base_id = last[0].id
                            except Exception:
                                pass
                            sent_ts = time.time()
                            await client.send_message(uid, cmd)
                            sent_peer = uid
                            print(f"  ✅ 发送成功: {cmd} → ID:{uid} (基线id={base_id})")
                        else:
                            # @username 目标：先解析实体再取基线 id，
                            # 否则 min_msg_id=None 会让验证轮询把整段历史消息都当成新消息
                            ent_u = await resolve_entity(client, uid_clean, verbose=False)
                            if ent_u is None:
                                raise ValueError(f"无法解析实体: {uid_clean}")
                            try:
                                last = await client.get_messages(ent_u, limit=1)
                                if last:
                                    base_id = last[0].id
                            except Exception:
                                pass
                            sent_ts = time.time()
                            await client.send_message(ent_u, cmd)
                            sent_peer = ent_u
                            print(f"  ✅ 发送成功: {cmd} → @{uid_clean} (基线id={base_id})")
                    except Exception as e1:
                        try:
                            entity = await resolve_entity(client, uid_clean, verbose=False)
                            if entity is None:
                                raise ValueError(f"无法解析实体: {uid_clean}")
                            try:
                                last = await client.get_messages(entity, limit=1)
                                if last:
                                    base_id = last[0].id
                            except Exception:
                                pass
                            sent_ts = time.time()
                            await client.send_message(entity, cmd)
                            sent_peer = entity
                            print(f"  ✅ 发送成功: {cmd} → ID:{uid_clean} (基线id={base_id}，已扫描对话列表)")
                        except Exception as e2:
                            err_text = f"{e1} | {e2}"
                            print(f"  ❌ 发送失败: {cmd} → {uid_clean}")
                            if 'You blocked this user' in err_text:
                                print("     🚫 原因：你已在 Telegram 拉黑该目标，请在 App 解除拉黑后重试")
                            elif 'Could not find the input entity' in err_text or '无法解析实体' in err_text:
                                print("     ℹ️ 原因：该账号无此用户缓存(access_hash)且不在对话列表，建议改用 @username 或手动私聊一次")
                            else:
                                print(f"     直接发送: {e1}")
                                print(f"     实体解析/重试: {e2}")
                            stats['sent_fail'] += 1
                            await asyncio.sleep(1.2)
                            continue

                    if sent_peer is not None:
                        sent_targets.append((uid_clean, cmd, sent_peer, base_id, sent_ts))
                    stats['sent_ok'] += 1
                    await asyncio.sleep(1.2)
                except Exception as e:
                    stats['sent_fail'] += 1
                    print(f"  ❌ 发送异常: {target.get('cmd', 'unknown')} → {target.get('uid', 'unknown')} ({e})")

            for uid_str, cmd, sent_peer, base_id, sent_ts in sent_targets:
                try:
                    handled = await handle_verification(
                        client, sent_peer, remark,
                        resend_cmd=None, min_msg_id=base_id, since_ts=sent_ts,
                    )
                    if handled:
                        stats['handled_verify'] += 1
                        await asyncio.sleep(1.5)
                        try:
                            await client.send_message(sent_peer, cmd)
                            print(f"  🔁 [{remark}] 验证处理后重发签到命令: {cmd} → {uid_str}")
                        except Exception as e:
                            print(f"  ⚠️ [{remark}] 重发签到命令失败 {uid_str}: {e}")
                            try:
                                raw_id = int(uid_str) if uid_str.lstrip('-').isdigit() else uid_str
                                await client.send_message(raw_id, cmd)
                                print(f"  🔁 [{remark}] 用原始ID重发成功: {cmd} → {raw_id}")
                            except Exception as e2:
                                print(f"  ⚠️ [{remark}] 原始ID重发也失败: {e2}")
                except Exception as e:
                    print(f"  ⚠️ [{remark}] 处理验证异常 {uid_str}: {e}")
                await asyncio.sleep(1)

        except Exception as e:
            print(f"❌ [{remark}] 签到失败: {e}")
        finally:
            try:
                await client.disconnect()
            except Exception:
                pass

    print("\n" + "="*60)
    firewall_print_stats()
    print(
        f"📊 本轮统计: 发送成功 {stats['sent_ok']} | 发送失败 {stats['sent_fail']} | "
        f"白名单跳过 {stats['skipped']} | 触发验证处理 {stats['handled_verify']} | "
        f"未授权账号 {stats['unauthorized']}/{stats['accounts_total']}"
    )
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] 签到执行完毕")
    return stats


def auto_checkin_worker():
    """自动签到后台线程"""
    global auto_checkin_running
    
    while auto_checkin_running:
        try:
            # 执行签到
            asyncio.run(do_checkin())
            
            # 如果还在运行，等待24小时
            if auto_checkin_running:
                print(f"\n⏰ 下次签到时间: {datetime.fromtimestamp(time.time() + 86400).strftime('%Y-%m-%d %H:%M:%S')}")
                
                # 每隔60秒检查一次是否需要停止
                for _ in range(1440):  # 24小时 = 1440分钟
                    if not auto_checkin_running:
                        break
                    time.sleep(60)
        except Exception as e:
            print(f"\n❌ 自动签到异常: {e}")
            if auto_checkin_running:
                print("⏰ 10分钟后重试...")
                for _ in range(10):
                    if not auto_checkin_running:
                        break
                    time.sleep(60)

def start_auto_checkin():
    """启动自动签到"""
    global auto_checkin_running, auto_checkin_thread
    
    if auto_checkin_running:
        print("\n⚠️  自动签到已在运行中")
        return
    
    targets = load_checkin_targets()
    if not targets:
        print("\n❌ 请先添加签到目标")
        return
    
    sessions = get_sessions()
    if not sessions:
        print("\n❌ 暂无可用账号")
        return
    
    auto_checkin_running = True
    auto_checkin_thread = threading.Thread(target=auto_checkin_worker, daemon=True)
    auto_checkin_thread.start()
    
    print("\n✅ 自动签到已启动")
    print("📅 将每隔24小时自动执行签到")
    print("💡 提示: 程序需要保持运行状态")

def stop_auto_checkin():
    """停止自动签到"""
    global auto_checkin_running
    
    if not auto_checkin_running:
        print("\n⚠️  自动签到未运行")
        return
    
    auto_checkin_running = False
    print("\n✅ 自动签到已停止")

def auto_checkin_menu():
    """自动签到管理菜单"""
    global auto_checkin_running
    
    while True:
        print("\n" + "="*60)
        print("                  自动签到管理")
        print("="*60)
        status = "✅ 运行中" if auto_checkin_running else "⭕ 已停止"
        print(f"  当前状态: {status}")
        print("-"*60)
        print("  1. 启动自动签到（每24小时）")
        print("  2. 停止自动签到")
        print("  3. 立即执行一次签到")
        print("  0. 返回主菜单")
        print("="*60)
        
        choice = input("\n请选择操作: ").strip()
        
        if choice == '1':
            start_auto_checkin()
        elif choice == '2':
            stop_auto_checkin()
        elif choice == '3':
            asyncio.run(do_checkin())
        elif choice == '0':
            break
        else:
            print("❌ 无效的选项")
        
        if choice != '0':
            input("\n按回车继续...")

def checkin_menu():
    """签到管理菜单"""
    while True:
        show_checkin_menu()
        choice = input("\n请选择操作: ").strip()
        
        if choice == '1':
            view_checkin_targets()
        elif choice == '2':
            add_checkin_target()
        elif choice == '3':
            edit_checkin_target()
        elif choice == '4':
            delete_checkin_target()
        elif choice == '5':
            asyncio.run(do_checkin())
        elif choice == '0':
            break
        else:
            print("❌ 无效的选项")
        
        input("\n按回车继续...")

def main():
    """主程序"""
    while True:
        show_main_menu()
        choice = input("\n请选择操作: ").strip()
        
        if choice == '1':
            view_accounts()
        elif choice == '2':
            asyncio.run(login_account())
        elif choice == '3':
            edit_remark()
        elif choice == '4':
            delete_account()
        elif choice == '5':
            checkin_menu()
        elif choice == '6':
            asyncio.run(do_checkin())
        elif choice == '7':
            auto_checkin_menu()
        elif choice == '0':
            # 停止自动签到
            global auto_checkin_running
            if auto_checkin_running:
                print("\n正在停止自动签到...")
                auto_checkin_running = False
                time.sleep(1)
            print("\n👋 再见！")
            break
        else:
            print("❌ 无效的选项，请重新选择")
        
        if choice != '0':
            input("\n按回车继续...")

if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print("\n\n👋 程序已退出")
    except Exception as e:
        print(f"\n❌ 程序错误: {e}")
