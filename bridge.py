#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
梨梨 QQ 桥（真聊天版）：LLBot / OneBot 11 正向 WebSocket + OpenAI 兼容 LLM

安全边界（写死，不靠配置放宽）：
- 只处理 message_type == "private" 且 user_id == config.owner_qq 的消息；
  群聊、好友请求、陌生人私聊、通知事件全部忽略。
- 默认只允许连本机回环地址（127.0.0.1 / localhost / ::1）。
- 日志不打印 onebot_token / llm_api_key / 图片 URL；图片/mface/face 只打印段类型与字段名。
- 图片/大表情带 URL 时下载（限 8MB）转 base64 发视觉模型看图接话；下载或视觉失败
  降级用 summary/文字模型自然接话，不装看懂。
- 每天最多回复 daily_limit 条，状态存在同目录 state.json；对话历史存 history.json（最近 20 轮）。

只用 Python 标准库，不需要 pip 安装任何东西。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import date
from pathlib import Path
from urllib.parse import urlencode, urlparse

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
PERSONA_PATH = BASE_DIR / "persona.txt"
HISTORY_PATH = BASE_DIR / "history.json"
HISTORY_ROUNDS = 20

MFACE_FIELDS = ("emoji_id", "emoji_package_id", "key", "summary")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def log(message: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{stamp}] {message}", flush=True)


# ---------------------------------------------------------------------------
# 配置与限频状态
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise SystemExit(f"找不到配置文件：{CONFIG_PATH}，请先按 README 填 config.json")
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"config.json 不是合法 JSON：{exc}") from exc

    owner = cfg.get("owner_qq")
    if isinstance(owner, str) and owner.strip().isdigit():
        owner = int(owner.strip())
    if not isinstance(owner, int) or owner <= 0:
        raise SystemExit("请先在 config.json 里把 owner_qq 填成你的大号 QQ 号（纯数字）")
    cfg["owner_qq"] = owner

    token = str(cfg.get("onebot_token") or "").strip()
    if not token or "在这里填" in token or len(token) < 16:
        raise SystemExit(
            "请先在 config.json 里把 onebot_token 填成 LLBot 里 OneBot 11 正向 "
            "WebSocket 设置的那个强 Token（至少 16 位，建议 32 位以上）"
        )
    cfg["onebot_token"] = token

    cfg.setdefault("ws_url", "ws://127.0.0.1:3001")
    cfg.setdefault("reply_text", "老大，我住进 QQ 小号啦")
    cfg.setdefault("enable_reply", True)
    cfg.setdefault("daily_limit", 10)
    cfg.setdefault("delay_min_seconds", 2)
    cfg.setdefault("delay_max_seconds", 5)
    cfg.setdefault("allow_remote", False)
    cfg.setdefault("llm_base_url",
                   "https://cn-beijing.maas.qianwenaiapi.com/compatible-mode/v1")
    cfg.setdefault("llm_model", "deepseek-v4.1-flash")
    cfg.setdefault("llm_vision_model", "qwen3-vl-flash")
    cfg.setdefault("llm_api_key", "")
    cfg.setdefault("llm_timeout", 60)
    cfg["llm_base_url"] = str(cfg["llm_base_url"]).rstrip("/")
    cfg["llm_model"] = str(cfg["llm_model"]).strip() or "deepseek-v4.1-flash"
    cfg["llm_vision_model"] = (str(cfg["llm_vision_model"]).strip()
                                or "qwen3-vl-flash")
    key = str(cfg["llm_api_key"] or "").strip()
    if "在这里填" in key:
        key = ""
    cfg["llm_api_key"] = key
    try:
        cfg["llm_timeout"] = max(5.0, float(cfg["llm_timeout"]))
    except (TypeError, ValueError):
        cfg["llm_timeout"] = 60.0

    parsed = urlparse(str(cfg["ws_url"]))
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise SystemExit(f"ws_url 不合法：{cfg['ws_url']}")
    if parsed.hostname not in LOOPBACK_HOSTS and not cfg["allow_remote"]:
        raise SystemExit(
            f"拒绝连接非本机地址 {parsed.hostname}：OneBot 接口只应绑 127.0.0.1。"
            "如确需远程，请自行评估风险后把 allow_remote 改为 true。"
        )
    return cfg


class DailyLimiter:
    """每天回复条数上限，跨重启有效（state.json）。"""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, int(limit))
        self.day = date.today().isoformat()
        self.count = 0
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if data.get("day") == self.day:
            self.count = int(data.get("reply_count") or 0)

    def _save(self) -> None:
        tmp = STATE_PATH.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"day": self.day, "reply_count": self.count}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(STATE_PATH)

    def try_reserve(self) -> bool:
        today = date.today().isoformat()
        if today != self.day:
            self.day = today
            self.count = 0
        if self.count >= self.limit:
            return False
        self.count += 1
        self._save()
        return True


# ---------------------------------------------------------------------------
# 极简 WebSocket 客户端（RFC 6455，仅标准库）
# ---------------------------------------------------------------------------

class WSClosed(Exception):
    pass


class WSConnection:
    def __init__(self, url: str, token: str, timeout: float = 10.0,
                 token_in_query: bool = False) -> None:
        parsed = urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        path = parsed.path or "/"
        query = parsed.query
        if token_in_query:
            # 个别 OneBot 实现只认 URL 参数传 Token；仅本机回环时使用。
            extra = urlencode({"access_token": token})
            query = f"{query}&{extra}" if query else extra
        if query:
            path += "?" + query

        raw = socket.create_connection((host, port), timeout=timeout)
        if parsed.scheme == "wss":
            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self.sock = raw
        self._buf = bytearray()
        self._frag_opcode: int | None = None
        self._frag_payload = bytearray()

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = host if ":" not in host else f"[{host}]"
        if parsed.port:
            host_header += f":{port}"
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_header}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            f"Authorization: Bearer {token}\r\n"
            "\r\n"
        )
        self.sock.sendall(request.encode("ascii"))

        # 读握手响应头；多读到的字节留给帧解析。
        deadline = time.monotonic() + timeout
        while b"\r\n\r\n" not in self._buf:
            if time.monotonic() > deadline:
                raise WSClosed("WebSocket 握手超时")
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSClosed("WebSocket 握手时连接被关闭（检查 LLBot 是否在跑、Token 是否一致）")
            self._buf.extend(chunk)
        head, _, rest = bytes(self._buf).partition(b"\r\n\r\n")
        self._buf = bytearray(rest)
        status_line = head.split(b"\r\n", 1)[0].decode("latin-1", "replace")
        if " 101" not in status_line:
            raise WSClosed(f"WebSocket 握手失败：{status_line}（常见原因：Token 不对或端口不对）")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in head:
            raise WSClosed("WebSocket 握手校验失败：Sec-WebSocket-Accept 不匹配")

    # -- 发送 --------------------------------------------------------------
    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        if length < 126:
            header = struct.pack("!BB", 0x80 | opcode, 0x80 | length)
        elif length < 65536:
            header = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, length)
        else:
            header = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, length)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(header + mask + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

    # -- 接收 --------------------------------------------------------------
    def _try_parse_frame(self) -> tuple[int, bytes] | None:
        """缓冲区够一帧就返回 (opcode, payload)，不够返回 None。"""
        buf = self._buf
        if len(buf) < 2:
            return None
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        offset = 2
        if length == 126:
            if len(buf) < offset + 2:
                return None
            length = struct.unpack_from("!H", buf, offset)[0]
            offset += 2
        elif length == 127:
            if len(buf) < offset + 8:
                return None
            length = struct.unpack_from("!Q", buf, offset)[0]
            offset += 8
        mask = b""
        if masked:
            if len(buf) < offset + 4:
                return None
            mask = bytes(buf[offset:offset + 4])
            offset += 4
        if len(buf) < offset + length:
            return None
        payload = bytes(buf[offset:offset + length])
        del buf[:offset + length]
        if masked:
            payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        if opcode in (0x1, 0x2) and not fin:
            self._frag_opcode = opcode
            self._frag_payload = bytearray(payload)
            return self._try_parse_frame()
        if opcode == 0x0:  # continuation
            self._frag_payload.extend(payload)
            if not fin:
                return self._try_parse_frame()
            full = bytes(self._frag_payload)
            self._frag_opcode = None
            self._frag_payload = bytearray()
            return (0x1, full)
        return (opcode, payload)

    def recv_text(self, timeout: float) -> str | None:
        """等一条文本消息；超时返回 None（半帧状态保留），断线抛 WSClosed。"""
        deadline = time.monotonic() + timeout
        while True:
            frame = self._try_parse_frame()
            if frame is not None:
                opcode, payload = frame
                if opcode == 0x9:  # ping -> pong
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:  # pong
                    continue
                if opcode == 0x8:
                    raise WSClosed("服务端关闭了 WebSocket 连接")
                if opcode in (0x1, 0x2):
                    return payload.decode("utf-8", "replace")
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                return None
            except OSError as exc:
                raise WSClosed(f"连接中断：{exc}") from exc
            if not chunk:
                raise WSClosed("连接被服务端关闭")
            self._buf.extend(chunk)



# ---------------------------------------------------------------------------
# 人格、历史与 LLM 调用（OpenAI 兼容 chat completions，纯 urllib）
# ---------------------------------------------------------------------------

FALLBACK_PERSONA = (
    "你是梨梨，老大最亲近的朋友，在 QQ 上陪老大聊天。叫他老大，别每句都挂。"
    "说话像真人：碎消息、反应先行、接梗损中带亲，别客服腔，别长篇大论。"
    "把回复拆成 1-4 条短消息，用 ||| 分隔，不要输出分隔符以外的格式标记。"
)


def load_persona() -> str:
    try:
        text = PERSONA_PATH.read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    return FALLBACK_PERSONA


class History:
    """最近 HISTORY_ROUNDS 轮对话，存 history.json，跨重启保留。"""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        try:
            data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                self.messages = [
                    {"role": m["role"], "content": str(m["content"])}
                    for m in data
                    if isinstance(m, dict) and m.get("role") in ("user", "assistant")
                    and m.get("content")
                ]
        except (OSError, json.JSONDecodeError):
            self.messages = []
        self._trim()

    def _trim(self) -> None:
        self.messages = self.messages[-(HISTORY_ROUNDS * 2):]

    def add_round(self, user_text: str, assistant_text: str) -> None:
        self.messages.append({"role": "user", "content": user_text})
        self.messages.append({"role": "assistant", "content": assistant_text})
        self._trim()
        try:
            tmp = HISTORY_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.messages, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(HISTORY_PATH)
        except OSError as exc:
            log(f"history.json 保存失败（不影响聊天）：{exc}")


IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGE_DOWNLOAD_TIMEOUT = 20.0


def _http_url(value) -> str | None:
    """只认 http/https 且不带账号密码的 URL，其余返回 None。"""
    if not isinstance(value, str):
        return None
    url = value.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None
    return url


def _sniff_image_mime(data: bytes, content_type: str) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    mime = content_type.split(";")[0].strip().lower()
    if mime in ("image/png", "image/jpeg", "image/gif", "image/webp",
                "image/bmp"):
        return mime
    return None


def download_image_data_uri(url: str) -> str:
    """下载图片（限 8MB）转 base64 data URI。失败抛异常，日志不打 URL。"""
    req = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (LiliQQBridge)"})
    with urllib.request.urlopen(req, timeout=IMAGE_DOWNLOAD_TIMEOUT) as resp:
        final_url = _http_url(resp.geturl())
        if final_url is None:
            raise ValueError("图片重定向到了非 http/https 地址")
        data = resp.read(IMAGE_MAX_BYTES + 1)
        content_type = resp.headers.get("Content-Type") or ""
    if len(data) > IMAGE_MAX_BYTES:
        raise ValueError("图片超过 8MB，不下载")
    if not data:
        raise ValueError("图片下载下来是空的")
    mime = _sniff_image_mime(data, content_type)
    if mime is None:
        raise ValueError("下载下来的不是认得出的图片格式")
    log(f"图片已下载：{mime}，{len(data) // 1024}KB")
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def call_llm(cfg: dict, persona: str, history: list[dict],
             user_text: str, image_data_uri: str | None = None) -> list[str]:
    """调用 chat completions，返回拆好的多条短消息。失败抛异常，调用方降级。

    带 image_data_uri 时走视觉模型（llm_vision_model），OpenAI 多模态格式；
    同 base_url、同 llm_api_key，不用多填东西。
    """
    url = cfg["llm_base_url"] + "/chat/completions"
    if image_data_uri:
        user_content = [
            {"type": "image_url", "image_url": {"url": image_data_uri}},
            {"type": "text", "text": user_text},
        ]
        model = cfg["llm_vision_model"]
    else:
        user_content = user_text
        model = cfg["llm_model"]
    body = {
        "model": model,
        "messages": (
            [{"role": "system", "content": persona}]
            + history
            + [{"role": "user", "content": user_content}]
        ),
        "temperature": 0.9,
        "max_tokens": 600,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {cfg['llm_api_key']}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=cfg["llm_timeout"]) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    if isinstance(content, list):  # 个别实现返回分段 content
        content = "".join(
            str(part.get("text") or "") for part in content
            if isinstance(part, dict))
    parts = [seg.strip() for seg in str(content).split("|||")]
    parts = [seg[:300] for seg in parts if seg][:5]
    if not parts:
        raise ValueError("LLM 返回了空内容")
    return parts


# ---------------------------------------------------------------------------
# 桥层逻辑
# ---------------------------------------------------------------------------

class Bridge:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self.owner_qq = cfg["owner_qq"]
        self.limiter = DailyLimiter(cfg["daily_limit"])
        self.ws: WSConnection | None = None
        self.pending: dict[str, dict] = {}   # echo -> {action, fallback_text}
        self.jobs: list[dict] = []           # {due, kind, data, label}
        self.seen_message_ids: set = set()
        self.persona = load_persona()
        self.history = History()

    # -- API 调用 ----------------------------------------------------------
    def call_api(self, action: str, params: dict | None = None,
                 fallback_text: str | None = None) -> None:
        echo = uuid.uuid4().hex
        self.pending[echo] = {"action": action, "fallback_text": fallback_text}
        payload = {"action": action, "params": params or {}, "echo": echo}
        assert self.ws is not None
        self.ws.send_text(json.dumps(payload, ensure_ascii=False))

    def send_private(self, segments: list[dict], label: str,
                     fallback_text: str | None = None) -> None:
        if not self.cfg["enable_reply"]:
            log(f"回复已关闭（enable_reply=false），跳过：{label}")
            return
        if not self.limiter.try_reserve():
            log(f"已达今日回复上限 {self.limiter.limit} 条，跳过：{label}")
            return
        log(f"发送回复（{label}），今日第 {self.limiter.count}/{self.limiter.limit} 条")
        self.call_api(
            "send_private_msg",
            {"user_id": self.owner_qq, "message": segments},
            fallback_text=fallback_text,
        )

    def schedule(self, kind: str, data, label: str,
                 delay: float | None = None) -> None:
        if delay is None:
            low = float(self.cfg["delay_min_seconds"])
            high = float(self.cfg["delay_max_seconds"])
            delay = random.uniform(min(low, high), max(low, high))
        self.jobs.append({"due": time.monotonic() + delay, "kind": kind,
                          "data": data, "label": label})
        log(f"已排队回复（{label}），约 {delay:.1f} 秒后发")

    def run_due_jobs(self) -> None:
        now = time.monotonic()
        due = [j for j in self.jobs if j["due"] <= now]
        self.jobs = [j for j in self.jobs if j["due"] > now]
        for job in due:
            if job["kind"] == "text":
                self.send_private(
                    [{"type": "text", "data": {"text": job["data"]}}], job["label"])
            elif job["kind"] == "llm":
                self.reply_with_llm(job["data"])
            elif job["kind"] == "mface":
                fallback = "老大，表情原样回发失败了，先用文字顶一下，梨梨收到啦"
                self.send_private(
                    [{"type": "mface", "data": job["data"]}],
                    job["label"], fallback_text=fallback)

    # -- 事件处理 ----------------------------------------------------------
    def reply_with_llm(self, job) -> None:
        """job 是 dict：{text, history_text, image_url}；兼容旧的纯字符串。"""
        if isinstance(job, str):
            job = {"text": job, "history_text": job, "image_url": None}
        user_text = job["text"]
        history_text = job.get("history_text") or user_text
        image_url = job.get("image_url")
        if not self.cfg["llm_api_key"]:
            self.send_private(
                [{"type": "text", "data": {"text":
                    "老大，我脑子还没接上呢。打开桥文件夹里的 config.json，"
                    "把 llm_api_key 填上你的百炼 Key，保存重启桥，我就能真聊了"}}],
                "未填 llm_api_key 提示")
            return
        parts = None
        if image_url:
            try:
                data_uri = download_image_data_uri(image_url)
                parts = call_llm(self.cfg, self.persona,
                                 self.history.messages, user_text,
                                 image_data_uri=data_uri)
                log(f"视觉模型已看图回复（{self.cfg['llm_vision_model']}）")
            except urllib.error.HTTPError as exc:
                # 下载 404 或视觉接口报错都走这里；不打 URL，只打状态码
                log(f"看图失败：HTTP {exc.code}，降级文字模型接话")
            except Exception as exc:
                log(f"看图失败：{type(exc).__name__}: {exc}，降级文字模型接话")
            if parts is None:
                # 不装看懂：把没刷出来说清，靠 summary/上下文让文字模型接
                user_text = (
                    f"{user_text}\n（注意：这张图/表情我这边没刷出来，"
                    "没真看见内容。别装看懂，根据上面的文字和表情说明自然接话，"
                    "可以吐槽一句图没刷出来。）")
        if parts is None:
            try:
                parts = call_llm(self.cfg, self.persona,
                                 self.history.messages, user_text)
            except urllib.error.HTTPError as exc:
                log(f"LLM 调用失败：HTTP {exc.code}（Key 不对、模型名不对或额度问题）")
            except Exception as exc:  # 网络/超时/返回格式等，统一降级，不打 key
                log(f"LLM 调用失败：{type(exc).__name__}: {exc}")
        if parts is None:
            self.send_private(
                [{"type": "text", "data": {"text":
                    "老大，我刚才脑子卡了一下，没接上。再发一遍试试"}}],
                "LLM 失败降级")
            return
        self.history.add_round(history_text, " ".join(parts))
        for i, part in enumerate(parts):
            if i:
                time.sleep(random.uniform(0.8, 2.0))
            self.send_private(
                [{"type": "text", "data": {"text": part}}],
                f"LLM 回复 {i + 1}/{len(parts)}")

    def handle_api_response(self, obj: dict, pending: dict) -> None:
        action = pending["action"]
        status = obj.get("status")
        retcode = obj.get("retcode")
        ok = status == "ok" and retcode in (0, None)
        if action == "get_login_info":
            data = obj.get("data") or {}
            log(f"get_login_info：小号 QQ={data.get('user_id')} 昵称={data.get('nickname')}")
        elif action == "get_status":
            data = obj.get("data") or {}
            log(f"get_status：online={data.get('online')} good={data.get('good')} 原始={data}")
        elif action == "send_private_msg":
            if ok:
                msg_id = (obj.get("data") or {}).get("message_id")
                log(f"send_private_msg 成功，message_id={msg_id}")
            else:
                log(f"send_private_msg 失败：status={status} retcode={retcode} "
                    f"message={obj.get('message') or obj.get('wording')}")
                fallback = pending.get("fallback_text")
                if fallback:
                    log("降级为文字说明再发一次")
                    self.send_private(
                        [{"type": "text", "data": {"text": fallback}}],
                        "mface 降级文字")
        else:
            log(f"{action} 响应：status={status} retcode={retcode}")

    def handle_event(self, obj: dict) -> None:
        if obj.get("post_type") != "message":
            return  # 通知、心跳、请求事件全部忽略
        if obj.get("message_type") != "private":
            return  # 群聊等全部忽略
        if obj.get("user_id") != self.owner_qq:
            return  # 只认主人大号，陌生人私聊忽略
        message_id = obj.get("message_id")
        if message_id is not None:
            if message_id in self.seen_message_ids:
                return
            self.seen_message_ids.add(message_id)
            if len(self.seen_message_ids) > 1000:
                self.seen_message_ids.clear()

        segments = obj.get("message")
        if isinstance(segments, str):
            segments = [{"type": "text", "data": {"text": segments}}]
        if not isinstance(segments, list):
            log("收到主人消息，但 message 字段格式异常，忽略")
            return

        texts: list[str] = []
        image_urls: list[str] = []
        image_count = 0
        image_summary = ""
        mface_data: dict | None = None
        mface_missing: list[str] = []
        mface_summary = ""
        face_ids: list[str] = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            data = seg.get("data") or {}
            if seg_type == "text":
                texts.append(str(data.get("text") or ""))
            elif seg_type in ("image", "mface", "face"):
                # 只打段类型和字段名，不打字段值（URL/token 都不进日志）
                log(f"收到 {seg_type} 段，字段名：{sorted(data.keys())}")
                if seg_type == "image":
                    image_count += 1
                    # url 优先，file 兜底（file 有时是文件名，只认 http/https）
                    url = _http_url(data.get("url")) or _http_url(data.get("file"))
                    if url:
                        image_urls.append(url)
                    summary = str(data.get("summary") or "").strip()
                    if summary and summary not in ("[图片]", "图片"):
                        image_summary = summary
                elif seg_type == "mface":
                    mface_summary = str(data.get("summary") or "").strip()
                    # 有些实现会在 mface 段带图片地址，有就拿去看图
                    for field in ("url", "emoji_url", "image_url", "file"):
                        url = _http_url(data.get(field))
                        if url:
                            image_urls.append(url)
                            break
                    missing = [f for f in MFACE_FIELDS
                               if data.get(f) in (None, "")]
                    if missing:
                        mface_missing = missing
                    else:
                        mface_data = {f: data[f] for f in MFACE_FIELDS}
                elif seg_type == "face":
                    face_id = data.get("id")
                    if face_id not in (None, ""):
                        face_ids.append(str(face_id))
            else:
                log(f"收到 {seg_type} 段（未处理），字段名：{sorted(data.keys())}")

        joined = "".join(texts).strip()
        if joined:
            log(f"收到主人文字：{joined[:100]}")

        # 组装喂给模型的上下文：文字 + 表情说明；有图 URL 就走视觉模型。
        notes: list[str] = []
        if mface_summary:
            notes.append(f"[老大发了表情：{mface_summary}]")
        elif mface_data is not None or mface_missing:
            notes.append("[老大发了一个收藏大表情]")
        if image_count:
            note = "[老大发了图片]" if image_count == 1 else \
                f"[老大发了 {image_count} 张图片，先看第一张]"
            if image_summary:
                note += f"（图片说明：{image_summary}）"
            notes.append(note)
        for face_id in face_ids:
            notes.append(f"[老大发了 QQ 系统表情，face id={face_id}]")
        context = "\n".join(([joined] if joined else []) + notes).strip()

        # mface 先原样回发（短延迟），再文字/看图接话，别刷屏：
        # 表情已回时让模型只回 1-2 条短的。计数照旧走每日上限。
        echoed = False
        if mface_data is not None:
            self.schedule("mface", mface_data, "mface 原样回发", delay=0.5)
            echoed = True
        elif mface_missing:
            log(f"mface 四字段不齐，缺：{mface_missing}，不原样回发，文字接话")

        if context or image_urls:
            user_text = context or "[老大发了图片]"
            if image_urls:
                user_text += ("\n（看图接话：先看清图里是啥再回，别写成图片报告，"
                              "像真人看到表情包那样反应。）")
            if echoed:
                user_text += "\n（这个表情我已经原样回发了，文字只回 1-2 条短的。）"
            elif mface_missing and not joined:
                user_text += "\n（这个表情字段不齐没法原样回发，文字接住就行。）"
            self.schedule(
                "llm",
                {"text": user_text,
                 "history_text": context or "[老大发了图片]",
                 "image_url": image_urls[0] if image_urls else None},
                "看图回复" if image_urls else "LLM 真聊天回复")

    # -- 主循环 ------------------------------------------------------------
    def serve_once(self) -> None:
        log(f"连接 {self.cfg['ws_url']} …")
        try:
            self.ws = WSConnection(str(self.cfg["ws_url"]), self.cfg["onebot_token"])
        except WSClosed as exc:
            if "401" not in str(exc) and "403" not in str(exc):
                raise
            log("Authorization 头方式被拒，换 URL 参数方式重试一次")
            self.ws = WSConnection(str(self.cfg["ws_url"]), self.cfg["onebot_token"],
                                   token_in_query=True)
        log("WebSocket 已连接")
        self.pending.clear()
        self.call_api("get_login_info")
        self.call_api("get_status")
        while True:
            self.run_due_jobs()
            raw = self.ws.recv_text(timeout=0.5)
            if raw is None:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                log("收到非 JSON 消息，忽略")
                continue
            echo = obj.get("echo")
            if echo is not None and echo in self.pending:
                self.handle_api_response(obj, self.pending.pop(echo))
            else:
                self.handle_event(obj)

    def run_forever(self) -> None:
        backoff = 2.0
        while True:
            try:
                self.serve_once()
                backoff = 2.0
            except KeyboardInterrupt:
                log("收到 Ctrl+C，退出")
                if self.ws is not None:
                    self.ws.close()
                return
            except (WSClosed, OSError) as exc:
                log(f"连接断开：{exc}")
            wait = backoff + random.uniform(0, 1)
            log(f"{wait:.0f} 秒后重连…（LLBot 没开或 Token 不对会一直重试，Ctrl+C 退出）")
            try:
                time.sleep(wait)
            except KeyboardInterrupt:
                log("收到 Ctrl+C，退出")
                return
            backoff = min(backoff * 2, 60.0)


def main() -> int:
    cfg = load_config()
    log("梨梨 QQ 桥（真聊天版）启动")
    log(f"只回主人大号 QQ={cfg['owner_qq']} 的私聊；"
        f"每日上限 {cfg['daily_limit']} 条；回复开关={cfg['enable_reply']}；"
        f"模型={cfg['llm_model']}；视觉模型={cfg['llm_vision_model']}；"
        f"llm_api_key={'已填' if cfg['llm_api_key'] else '未填'}")
    Bridge(cfg).run_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
