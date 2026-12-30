import os
import asyncio
import logging
import html
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from pydantic import BaseModel
import httpx

from database import (
    init_db,
    add_subscription,
    remove_subscription,
    list_subscriptions,
    get_subscribers_for_event,
    record_seen_namespace,
    get_cached_namespaces
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("argocd-telegram-bot")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ARGOCD_URL = os.getenv("ARGOCD_URL", "https://argocd.internal.ih1.thinklabs.com.vn").rstrip("/")
TZ_OFFSET_HOURS = int(os.getenv("TZ_OFFSET_HOURS", "7"))
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))

if not TELEGRAM_BOT_TOKEN:
    logger.warning("WARNING: TELEGRAM_BOT_TOKEN is not set! Bot will not be able to interact with Telegram.")

TELEGRAM_API_BASE = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"


# -------------------------------------------------------------
# Data models
# -------------------------------------------------------------
class ArgoWebhookPayload(BaseModel):
    app_name: str
    namespace: Optional[str] = "default"
    project: Optional[str] = "default"
    sync_status: Optional[str] = "Unknown"
    health_status: Optional[str] = "Unknown"
    phase: Optional[str] = ""
    revision: Optional[str] = ""
    message: Optional[str] = ""
    trigger: Optional[str] = ""
    pod_name: Optional[str] = None
    pod: Optional[str] = None
    pods: Optional[Any] = None
    finished_at: Optional[str] = None
    timestamp: Optional[str] = None


BOT_COMMANDS = [
    {"command": "sub", "description": "Đăng ký nhận thông báo (vd: /sub owlla-dev)"},
    {"command": "unsub", "description": "Hủy nhận thông báo namespace"},
    {"command": "list", "description": "Danh sách namespace đang theo dõi"},
    {"command": "namespaces", "description": "Xem danh sách namespace trên ArgoCD"},
    {"command": "ns", "description": "Xem nhanh danh sách namespace"},
    {"command": "myid", "description": "Xem Chat ID và Topic ID của nhóm"},
    {"command": "help", "description": "Xem hướng dẫn chi tiết"},
    {"command": "ping", "description": "Kiểm tra kết nối của bot"},
]

async def register_bot_commands():
    """Tự động đăng ký menu lệnh với Telegram để hiển thị khi gõ '/'"""
    if not TELEGRAM_BOT_TOKEN:
        return
    url = f"{TELEGRAM_API_BASE}/setMyCommands"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json={"commands": BOT_COMMANDS})
            if resp.status_code == 200:
                logger.info("Bot commands registered successfully with Telegram.")
            else:
                logger.warning(f"Failed to register commands: {resp.text}")
    except Exception as e:
        logger.error(f"Error registering bot commands: {e}")


# -------------------------------------------------------------
# Telegram API Helpers
# -------------------------------------------------------------
async def send_telegram_message(
    chat_id: int,
    text: str,
    thread_id: Optional[int] = None,
    reply_markup: Optional[Dict[str, Any]] = None,
    parse_mode: str = "HTML"
) -> bool:
    if not TELEGRAM_BOT_TOKEN:
        return False
    
    url = f"{TELEGRAM_API_BASE}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": parse_mode,
        "disable_web_page_preview": True
    }
    if thread_id:
        payload["message_thread_id"] = thread_id
    if reply_markup:
        payload["reply_markup"] = reply_markup

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
            if resp.status_code != 200:
                logger.error(f"Telegram API error {resp.status_code} sending to {chat_id}: {resp.text}")
                return False
            return True
    except Exception as e:
        logger.error(f"Failed to send telegram message to {chat_id}: {e}")
        return False


async def get_argocd_namespaces() -> Dict[str, List[str]]:
    """Lấy danh sách các namespace và danh sách app từ K8s in-cluster API hoặc cache database."""
    token_file = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    ca_file = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    if os.path.exists(token_file):
        try:
            with open(token_file, "r") as f:
                token = f.read().strip()
            url = "https://kubernetes.default.svc/apis/argoproj.io/v1alpha1/namespaces/argocd/applications"
            async with httpx.AsyncClient(verify=ca_file, timeout=6.0) as client:
                resp = await client.get(url, headers={"Authorization": f"Bearer {token}"})
                if resp.status_code == 200:
                    data = resp.json()
                    result: Dict[str, List[str]] = {}
                    for item in data.get("items", []):
                        app_name = item.get("metadata", {}).get("name", "")
                        ns = (item.get("spec", {}).get("destination", {}).get("namespace") or "default").strip().lower()
                        result.setdefault(ns, []).append(app_name)
                        record_seen_namespace(ns, app_name)
                    return dict(sorted(result.items()))
        except Exception as e:
            logger.warning(f"Could not query K8s API directly: {e}")

    # Fallback: đọc từ database đã lưu lại từ các event
    cached = get_cached_namespaces()
    result = {}
    for row in cached:
        ns = row["namespace"]
        apps = [a for a in (row["app_names"] or "").split(",") if a]
        result[ns] = apps
    return result


IGNORED_INFRA_KEYWORDS = (
    "redis",
    "postgres",
    "postgresql",
    "mysql",
    "mariadb",
    "mongo",
    "mongodb",
    "rabbitmq",
    "minio",
    "haproxy",
    "kafka",
    "zookeeper",
    "elasticsearch",
    "opensearch",
)


def is_infra_workload(workload_name: str, app_name: str) -> bool:
    """Kiểm tra xem workload có phải thành phần hạ tầng/database/cache đi kèm cần loại trừ không."""
    name_lower = workload_name.lower()
    app_lower = app_name.lower()

    for kw in IGNORED_INFRA_KEYWORDS:
        if name_lower == kw or name_lower.startswith(f"{kw}-") or name_lower.endswith(f"-{kw}") or f"-{kw}-" in name_lower:
            if not (app_lower == kw or app_lower.startswith(f"{kw}-") or f"-{kw}-" in app_lower):
                return True
    return False

async def get_synced_pods(app_name: str, namespace: str, error_message: Optional[str] = None) -> List[str]:
    """Lấy danh sách các Pod thực tế của các workload (Deployment/StatefulSet) thực sự được sync/cập nhật."""
    token_file = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    ca_file = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
    if not os.path.exists(token_file) or not app_name or not namespace:
        return []

    try:
        with open(token_file, "r") as f:
            token = f.read().strip()
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Truy vấn Application từ ArgoCD để lấy danh sách workload vừa được sync và thời điểm sync
        argo_url = f"https://kubernetes.default.svc/apis/argoproj.io/v1alpha1/namespaces/argocd/applications/{app_name}"
        changed_workloads = []
        all_workloads = []
        sync_time: Optional[datetime] = None

        async with httpx.AsyncClient(verify=ca_file, timeout=5.0) as client:
            resp = await client.get(argo_url, headers=headers)
            if resp.status_code == 200:
                app_data = resp.json()
                op_state = app_data.get("status", {}).get("operationState", {})
                started_at_str = op_state.get("startedAt")
                if started_at_str:
                    try:
                        sync_time = datetime.fromisoformat(started_at_str.replace("Z", "+00:00"))
                    except Exception:
                        pass

                sync_res = op_state.get("syncResult", {}).get("resources", [])
                if not sync_res:
                    sync_res = app_data.get("status", {}).get("resources", [])

                for res in sync_res:
                    kind = res.get("kind", "")
                    name = res.get("name", "")
                    msg = (res.get("message") or "").lower()

                    if kind in ["Deployment", "StatefulSet", "Rollout", "DaemonSet"] and name:
                        if name not in all_workloads:
                            all_workloads.append(name)
                        # Chỉ lấy những workload thực sự bị thay đổi (configured, created, updated)
                        if any(kw in msg for kw in ["configured", "created", "updated"]):
                            if name not in changed_workloads:
                                changed_workloads.append(name)

            # Ưu tiên lấy những workload thực sự thay đổi trong lần sync này.
            target_workloads = changed_workloads if changed_workloads else all_workloads
            if not target_workloads:
                return []

            # Lọc bỏ các workload hạ tầng (redis, db, proxy...) nếu app có chứa các workload ứng dụng khác
            app_workloads = [w for w in target_workloads if not is_infra_workload(w, app_name)]
            if app_workloads:
                target_workloads = app_workloads

            # 2. Truy vấn danh sách Pods trong namespace đích để map tên Pod thực tế
            pod_url = f"https://kubernetes.default.svc/api/v1/namespaces/{namespace}/pods"
            resp_pod = await client.get(pod_url, headers=headers)
            if resp_pod.status_code == 200:
                pod_data = resp_pod.json()
                all_pods = []
                pod_created_times = {}

                for p in pod_data.get("items", []):
                    p_name = p.get("metadata", {}).get("name", "")
                    phase = p.get("status", {}).get("phase", "")
                    if p_name and phase in ["Running", "Pending", "ContainerCreating", "CrashLoopBackOff"]:
                        all_pods.append(p_name)
                        created_str = p.get("metadata", {}).get("creationTimestamp", "")
                        if created_str:
                            try:
                                pod_created_times[p_name] = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                            except Exception:
                                pass

                # Nếu có thông báo lỗi chỉ đích danh 1 pod (vd: "in pod backend-dev-6bc58b755c-hgs8p")
                if error_message:
                    for p in all_pods:
                        if p.lower() in error_message.lower():
                            return [p]

                # Với mỗi workload được sync, tìm pod MỚI NHẤT của workload đó.
                # Cách này khắc phục triệt để lỗi:
                # 1. Nhặt nhầm pod cũ nếu có nhiều pod cùng tồn tại trong quá trình rollout.
                # 2. Ngưỡng thời gian quá hẹp (tăng lên 15 phút nếu thiếu sync_time để đủ thời gian pull image).
                now = datetime.now(timezone.utc)
                if sync_time:
                    threshold = sync_time - timedelta(seconds=60)
                else:
                    threshold = now - timedelta(minutes=15)

                candidate_pods = []
                for w in target_workloads:
                    # Lấy tất cả pod thuộc workload này
                    matching_pods = [p for p in all_pods if p.startswith(f"{w}-")]
                    for p in matching_pods:
                        # Lấy tất cả các pod thực sự được tạo trong đợt deploy này (kể cả replicas >= 2)
                        if pod_created_times.get(p) and pod_created_times[p] >= threshold:
                            if p not in candidate_pods:
                                candidate_pods.append(p)

                if candidate_pods:
                    return sorted(candidate_pods)

                # Nếu không có pod nào mới tạo trong khoảng thời gian này
                # (ví dụ: sync ConfigMap, Ingress, Secret hoặc kiểm tra cấu hình mà không đổi pod),
                # trả về rỗng để bot không hiển thị mục Pods đã cập nhật gây hiểu lầm.
                return []
    except Exception as e:
        logger.warning(f"Error getting synced pods for app {app_name} in {namespace}: {e}")
    return []


# -------------------------------------------------------------
# Telegram Bot Command Processing
# -------------------------------------------------------------
HELP_TEXT = """🤖 <b>ArgoCD Notification Bot</b>

<b>Danh sách lệnh:</b>
• <code>/namespaces</code> (hoặc <code>/ns</code>) : Xem các namespace đang có trên ArgoCD.
• <code>/sub &lt;namespace&gt;</code> : Đăng ký nhận toàn bộ thông báo của namespace.
• <code>/sub &lt;namespace&gt; failed</code> : Chỉ nhận thông báo khi deploy thất bại/lỗi.
• <code>/sub all</code> : Nhận thông báo của <b>tất cả</b> namespaces.
• <code>/unsub &lt;namespace&gt;</code> : Hủy nhận thông báo của namespace.
• <code>/unsub all</code> : Hủy toàn bộ đăng ký trong chat này.
• <code>/list</code> : Xem các namespace chat/topic này đang theo dõi.
• <code>/myid</code> : Xem Chat ID và Topic ID hiện tại.
• <code>/ping</code> : Kiểm tra bot còn hoạt động không.

<i>Ví dụ:</i>
<code>/namespaces</code>
<code>/sub owlla-dev</code>
<code>/sub medguard-dev failed</code>
"""

async def process_telegram_message(message: Dict[str, Any]):
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    chat_title = chat.get("title") or chat.get("username") or chat.get("first_name", "Unknown")
    thread_id = message.get("message_thread_id")
    text = (message.get("text") or "").strip()

    if not chat_id or not text.startswith("/"):
        return

    # Tách command và args
    parts = text.split()
    cmd = parts[0].split("@")[0].lower()  # Bỏ @bot_username nếu có
    args = parts[1:]

    if cmd in ["/start", "/help"]:
        await send_telegram_message(chat_id, HELP_TEXT, thread_id)

    elif cmd == "/ping":
        await send_telegram_message(chat_id, "🏓 <b>Pong!</b> ArgoCD Bot đang hoạt động bình thường.", thread_id)

    elif cmd == "/myid":
        info = f"🆔 <b>Thông tin Chat:</b>\n• Chat ID: <code>{chat_id}</code>\n• Chat Title: <b>{html.escape(str(chat_title))}</b>"
        if thread_id:
            info += f"\n• Topic ID (Thread): <code>{thread_id}</code>"
        await send_telegram_message(chat_id, info, thread_id)

    elif cmd == "/sub":
        if not args:
            await send_telegram_message(
                chat_id, 
                "⚠️ <b>Thiếu tên namespace!</b>\nCú pháp: <code>/sub &lt;namespace&gt; [failed]</code>\nVí dụ: <code>/sub owlla-dev</code>", 
                thread_id
            )
            return

        ns = args[0]
        level = "failed" if len(args) > 1 and args[1].lower() in ["failed", "fail", "error"] else "all"

        success = add_subscription(chat_id, thread_id, ns, level, chat_title)
        if success:
            level_desc = "chỉ khi có lỗi (failed/degraded)" if level == "failed" else "toàn bộ (thành công + thất bại)"
            topic_str = f" tại Topic <code>{thread_id}</code>" if thread_id else ""
            msg = (
                f"✅ <b>Đã đăng ký thành công!</b>\n"
                f"• Namespace: <code>{html.escape(ns)}</code>\n"
                f"• Chế độ: <i>{level_desc}</i>\n"
                f"• Nhóm/Chat: <b>{html.escape(str(chat_title))}</b>{topic_str}"
            )
        else:
            msg = "❌ Có lỗi xảy ra khi lưu đăng ký vào database. Vui lòng thử lại sau."
        await send_telegram_message(chat_id, msg, thread_id)

    elif cmd == "/unsub":
        if not args:
            await send_telegram_message(
                chat_id, 
                "⚠️ <b>Thiếu tên namespace cần hủy!</b>\nCú pháp: <code>/unsub &lt;namespace&gt;</code>\nVí dụ: <code>/unsub owlla-dev</code>", 
                thread_id
            )
            return

        ns = args[0]
        deleted_count = remove_subscription(chat_id, thread_id, ns)
        if deleted_count > 0:
            msg = f"🗑 <b>Đã hủy theo dõi</b> thành công cho namespace: <code>{html.escape(ns)}</code>"
        else:
            msg = f"ℹ️ Nhóm này chưa đăng ký nhận tin của namespace <code>{html.escape(ns)}</code>."
        await send_telegram_message(chat_id, msg, thread_id)

    elif cmd == "/list":
        subs = list_subscriptions(chat_id, thread_id)
        if not subs:
            topic_str = f" tại Topic {thread_id}" if thread_id else ""
            await send_telegram_message(
                chat_id, 
                f"📭 Hiện tại chat này{topic_str} chưa đăng ký nhận thông báo từ namespace nào.\nSử dụng <code>/sub &lt;namespace&gt;</code> để đăng ký.", 
                thread_id
            )
            return

        lines = [f"📋 <b>Danh sách namespace đang theo dõi:</b>"]
        for s in subs:
            level_badge = "🔴 Chỉ báo lỗi" if s["notify_level"] == "failed" else "🟢 Toàn bộ"
            lines.append(f"• <code>{html.escape(s['namespace'])}</code> ({level_badge})")
        
        await send_telegram_message(chat_id, "\n".join(lines), thread_id)

    elif cmd in ["/namespaces", "/ns"]:
        ns_map = await get_argocd_namespaces()
        if not ns_map:
            await send_telegram_message(
                chat_id,
                "ℹ️ <b>Chưa có dữ liệu namespace từ ArgoCD.</b>\n<i>(Khi có event sync đầu tiên hoặc cấp quyền đọc K8s, bot sẽ tự động cập nhật danh sách).</i>",
                thread_id
            )
            return

        lines = [f"🏷️ <b>Danh sách Namespaces trên ArgoCD ({len(ns_map)}):</b>\n"]
        for ns, apps in ns_map.items():
            if apps:
                app_count = len(apps)
                preview = ", ".join(apps[:3])
                if len(apps) > 3:
                    preview += f", +{len(apps)-3}..."
                lines.append(f"• <code>{html.escape(ns)}</code> ({app_count} apps: <i>{html.escape(preview)}</i>)")
            else:
                lines.append(f"• <code>{html.escape(ns)}</code>")

        lines.append("\n💡 <i>Gõ <code>/sub &lt;namespace&gt;</code> để đăng ký nhận thông báo.</i>")
        await send_telegram_message(chat_id, "\n".join(lines), thread_id)


# -------------------------------------------------------------
# Background Telegram Long-Polling Loop
# -------------------------------------------------------------
async def telegram_polling_worker():
    if not TELEGRAM_BOT_TOKEN:
        logger.warning("TELEGRAM_BOT_TOKEN is not configured, skipping Telegram polling worker.")
        return

    logger.info("Starting Telegram long-polling worker...")
    offset = 0
    while True:
        try:
            url = f"{TELEGRAM_API_BASE}/getUpdates"
            params = {"offset": offset, "timeout": 20, "allowed_updates": ["message"]}
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.get(url, params=params)
                if resp.status_code == 200:
                    data = resp.json()
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1
                        if "message" in update:
                            await process_telegram_message(update["message"])
                elif resp.status_code == 409:
                    logger.warning("Conflict: another bot instance is polling with same token. Waiting 10s...")
                    await asyncio.sleep(10)
                else:
                    logger.warning(f"Polling HTTP {resp.status_code}: {resp.text}")
                    await asyncio.sleep(3)
        except asyncio.CancelledError:
            logger.info("Polling worker cancelled.")
            break
        except Exception as e:
            logger.error(f"Polling error: {e}")
            await asyncio.sleep(4)


# -------------------------------------------------------------
# Application Lifespan
# -------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    init_db()
    await register_bot_commands()
    polling_task = asyncio.create_task(telegram_polling_worker())
    yield
    # Shutdown
    polling_task.cancel()
    try:
        await polling_task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="ArgoCD Telegram Bot", lifespan=lifespan)


# -------------------------------------------------------------
# Webhook Receiver from ArgoCD Notifications
# -------------------------------------------------------------
@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


def format_event_timestamp(raw_timestamp: Optional[str] = None) -> str:
    """Chuyển đổi timestamp ISO-8601 sang múi giờ local, fallback về thời điểm hiện tại."""
    dt: Optional[datetime] = None
    if raw_timestamp:
        cleaned = raw_timestamp.strip()
        if cleaned and cleaned.lower() not in ("none", "null", "<no value>"):
            try:
                parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                dt = parsed.astimezone(LOCAL_TZ)
            except ValueError:
                logger.warning(f"Invalid timestamp format received: {raw_timestamp}")
    if dt is None:
        dt = datetime.now(LOCAL_TZ)
    return f"{dt.strftime('%d/%m/%Y %H:%M:%S')} UTC{TZ_OFFSET_HOURS:+d}"


@app.post("/webhook/argocd", status_code=status.HTTP_200_OK)
async def handle_argocd_webhook(payload: ArgoWebhookPayload):
    app_name = payload.app_name or "unknown"
    namespace = (payload.namespace or "default").strip()
    project = payload.project or "default"
    sync_status = payload.sync_status or "Unknown"
    health_status = payload.health_status or "Unknown"
    revision = payload.revision or ""
    message = payload.message or ""
    phase = payload.phase or ""

    logger.info(f"Received ArgoCD event: app={app_name}, namespace={namespace}, sync={sync_status}, health={health_status}")

    # Ghi nhận namespace và app_name vào cache
    record_seen_namespace(namespace, app_name)

    # Xác định mức độ nghiêm trọng
    is_failed = False
    if (
        sync_status.lower() in ["failed", "unknown"] 
        or health_status.lower() in ["degraded", "missing"] 
        or phase.lower() in ["failed", "error"]
    ):
        is_failed = True

    # Biểu tượng trạng thái
    if is_failed:
        header_icon = "🚨"
        status_title = "Deployment thất bại"
        status_icon = "❌"
    elif sync_status.lower() == "synced" and health_status.lower() == "healthy":
        header_icon = "🚀"
        status_title = "Deployment thành công"
        status_icon = "✅"
    else:
        header_icon = "🔄"
        status_title = f"Cập nhật trạng thái ({sync_status})"
        status_icon = "🔄"

    # Lấy thông tin Pods từ payload hoặc tự động query K8s API
    pod_list = []
    if payload.pod_name:
        pod_list.append(str(payload.pod_name).strip())
    elif payload.pod:
        pod_list.append(str(payload.pod_name or payload.pod).strip())
    elif payload.pods:
        if isinstance(payload.pods, list):
            pod_list.extend([str(p).strip() for p in payload.pods if p])
        elif isinstance(payload.pods, str):
            pod_list.extend([p.strip() for p in payload.pods.split(",") if p.strip()])

    if not pod_list and app_name and namespace:
        pod_list = await get_synced_pods(app_name, namespace, error_message=message)

    event_time = format_event_timestamp(payload.finished_at or payload.timestamp)

    # Format message HTML
    argo_app_url = f"{ARGOCD_URL}/applications/{app_name}"

    lines = [
        f"{header_icon} <b>ArgoCD ih1 · {status_title}</b>",
        "",
        f"🏷 <b>Namespace:</b> <code>{html.escape(namespace)}</code>",
        f"{status_icon} <b>Status:</b> {html.escape(sync_status)} · {html.escape(health_status)}",
        f"🕒 <b>Thời gian:</b> <code>{html.escape(event_time)}</code>",
    ]

    if pod_list:
        pod_title = "Pod đã cập nhật" if len(pod_list) == 1 else "Pods đã cập nhật"
        lines.append("")
        lines.append(f"📦 <b>{pod_title}:</b>")
        for p in pod_list:
            lines.append(f"<code>{html.escape(p)}</code>")

    if is_failed and message and message.strip() and message.strip().lower() != "none":
        clean_msg = message.strip()
        if len(clean_msg) > 300:
            clean_msg = clean_msg[:300] + "..."
        lines.append("")
        lines.append(f"📝 <b>Chi tiết:</b>\n<pre>{html.escape(clean_msg)}</pre>")

    msg_text = "\n".join(lines)

    reply_markup = {
        "inline_keyboard": [
            [
                {"text": "🌐 Mở trong ArgoCD", "url": argo_app_url}
            ]
        ]
    }

    # Tìm danh sách chat_id đã subscribe namespace này
    subscribers = get_subscribers_for_event(namespace, is_failed)
    if not subscribers:
        logger.info(f"No subscribers found for namespace '{namespace}' (is_failed={is_failed})")
        return {"status": "success", "sent_count": 0, "subscribers": 0}

    logger.info(f"Delivering notification to {len(subscribers)} subscribers for namespace '{namespace}'")
    sent_count = 0
    for sub in subscribers:
        ok = await send_telegram_message(
            chat_id=sub["chat_id"],
            text=msg_text,
            thread_id=sub["thread_id"],
            reply_markup=reply_markup
        )
        if ok:
            sent_count += 1

    return {"status": "success", "sent_count": sent_count, "subscribers": len(subscribers)}
