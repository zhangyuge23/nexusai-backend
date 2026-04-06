# ============================================================
# AI 数字人克隆模块 - 扩展端点
# 追加到 main.py 末尾
# ============================================================

import os, wave, subprocess
from datetime import timedelta

# 环境变量
KUHUYUN_API_KEY = os.getenv("KUHUYUN_API_KEY", "your_key_here")
TTS_BASE_URL = os.getenv("TTS_BASE_URL", "http://47.102.112.18:9876")
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "127.0.0.1:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin123")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "nexusai")
MINIO_PUBLIC_URL = os.getenv("MINIO_PUBLIC_URL", "http://47.102.112.18:9000")
CALLBACK_URL = os.getenv("CALLBACK_URL", "http://47.102.112.18:4000/api/v1/clone/webhook/kuhuyun")

# MinIO 客户端 (懒加载)
_minio_client = None
def get_minio():
    global _minio_client
    if _minio_client is None:
        from minio import Minio
        _minio_client = Minio(
            MINIO_ENDPOINT,
            access_key=MINIO_ACCESS_KEY,
            secret_key=MINIO_SECRET_KEY,
            secure=False
        )
    return _minio_client

# ============ 扩展数据库表 ============
def init_clone_tables():
    with get_db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS clone_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT UNIQUE NOT NULL,
            uid TEXT NOT NULL,
            video_object_key TEXT,
            template_id TEXT,
            voice_id TEXT,
            script_text TEXT,
            status TEXT DEFAULT 'pending',
            result_video_url TEXT,
            cost_credits REAL DEFAULT 0,
            error_msg TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )""")
init_clone_tables()

# ============ Pydantic 模型 ============
class CloneTaskRequest(BaseModel):
    video_object_key: Optional[str] = None
    template_id: Optional[str] = None
    voice_id: Optional[str] = None
    script_text: str
    uid: str = "default"
    # 非极速模式：预制音频（已上传到MinIO的音频object_key，跳过合成步骤）
    input_audio_object_key: Optional[str] = None
    # 非极速模式：视频模板URL（直接作为templateVideoId传给Kuhuyun）
    video_url: Optional[str] = None

# ============ 辅助函数 ============
def get_audio_duration(file_path: str) -> float:
    """获取 WAV 音频时长（秒）"""
    try:
        with wave.open(file_path, 'rb') as w:
            frames = w.getnframes()
            rate = w.getframerate()
            return frames / float(rate)
    except Exception:
        # 回退到 ffprobe
        result = subprocess.run(
            ['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', file_path],
            capture_output=True, text=True
        )
        return float(result.stdout.strip())

def calc_credits(duration_secs: float) -> float:
    """向上取整秒数 * 0.035"""
    import math
    return math.ceil(duration_secs) * 0.035

# ============ API 端点 ============

@app.get("/api/v1/storage/presign")
async def get_presign_url(
    filename: str = Query(..., description="文件名, 如 test.mp4"),
    content_type: str = Query("video/mp4", description="MIME 类型")
):
    """获取 MinIO 预签名上传 URL"""
    import uuid as _uuid
    obj_key = f"videos/{_uuid.uuid4().hex[:8]}_{filename}"
    mc = get_minio()
    url = mc.presigned_put_object(MINIO_BUCKET, obj_key, expires=timedelta(seconds=3600))
    # 将内部地址替换为公网地址
    url = url.replace(MINIO_ENDPOINT, MINIO_PUBLIC_URL.replace("http://", "").replace("https://", ""))
    return {"code": 200, "data": {"upload_url": url, "object_key": obj_key}}


@app.post("/api/v1/clone/create_task")
async def create_clone_task(req: CloneTaskRequest):
    """提交克隆任务

    支持三种模式：
    1. 非极速模式（传视频+预制音频）：input_audio_object_key + video_url
       -> 直接用预制音频URL，跳过合成
    2. 非极速模式（传视频模板URL）：video_url
       -> 直接用video_url作为templateVideoId，音频走合成
    3. 极速模式（template_id + voice_id，或 video_object_key）
       -> 原有逻辑
    """
    import uuid as _uuid

    task_id = f"TASK_{_uuid.uuid4().hex[:12]}"
    mc = get_minio()

    # ===== 判断模式：极速模式 vs 非极速模式 =====
    is_express_mode = bool(req.template_id and req.voice_id)
    has_premade_audio = bool(req.input_audio_object_key)
    has_video_url = bool(req.video_url)

    # --- 极速模式: 复用历史 template_id + voice_id ---
    if is_express_mode:
        voice_id = req.voice_id
        audio_url = None          # 稍后合成
        template_video_id = ""    # Kuhuyun 极速模式不需要
    elif has_premade_audio:
        # --- 非极速模式：预制音频（跳过合成步骤）---
        # 直接用预制音频的 MinIO URL（设置较长过期 7天）
        audio_url = mc.presigned_get_object(
            MINIO_BUCKET, req.input_audio_object_key,
            expires=timedelta(seconds=604800)
        ).replace('http://127.0.0.1:9000', 'http://ai.aigenhub.xyz/nexus')
        voice_id = ""
        template_video_id = ""
        duration = 0.0           # 预制音频不收费（已在上游计费）
        credits = 0.0
        # 直接进入 Kuhuyun 调用（跳过后续合成逻辑）
        async with httpx.AsyncClient(timeout=30.0) as client:
            kuhu_resp = await client.post(
                "https://api.kuhuyun.com/api/ai/human123",
                data={
                    "key": KUHUYUN_API_KEY,
                    "type": "start",
                    "templateVideoId": req.video_url or "",
                    "templateId": req.template_id or "",
                    "inputAudioUrl": audio_url,
                    "callbackUrl": CALLBACK_URL
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
            kuhu_result = kuhu_resp.json()
        # 提取 Kuhuyun 返回的 task_id
        kuhuyun_task_id = kuhu_result.get("data", {}).get("taskId", "") if isinstance(kuhu_result, dict) else ""

        # 入库（预制音频不计费）
        with get_db() as db:
            db.execute("""INSERT INTO clone_tasks
                (task_id, uid, video_object_key, template_id, voice_id, script_text, status, cost_credits, kuhuyun_task_id)
                VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?)""",
                (task_id, req.uid, req.video_object_key, req.template_id or "",
                 req.input_audio_object_key, req.script_text, credits, kuhuyun_task_id))
        return {"code": 200, "data": {"task_id": task_id, "status": "processing", "kuhuyun_task_id": kuhuyun_task_id}}
    elif has_video_url:
        # --- 非极速模式：传 video_url 作为 templateVideoId，音频走合成 ---
        template_video_id = req.video_url
        voice_id = None
        audio_url = None          # 稍后合成
        duration = 0.0
        credits = 0.0
    elif req.video_object_key:
        # --- 标准模式: 从视频提取音频 -> 克隆声音 ---
        local_video = f"/tmp/clone_video_{task_id}.mp4"
        local_audio = f"/tmp/clone_40s_{task_id}.wav"
        try:
            mc.fget_object(MINIO_BUCKET, req.video_object_key, local_video)
            # FFmpeg 提取前40秒音频
            subprocess.run([
                'ffmpeg', '-y', '-i', local_video,
                '-t', '40', '-vn',
                '-acodec', 'pcm_s16le', '-ar', '16000', '-ac', '1',
                local_audio
            ], capture_output=True, check=True)
            # 转 Base64
            import base64
            with open(local_audio, 'rb') as f:
                audio_b64 = base64.b64encode(f.read()).decode()
            # 调用 TTS /clone-voice
            async with httpx.AsyncClient(timeout=120.0) as client:
                resp = await client.post(f"{TTS_BASE_URL}/clone-voice", json={
                    "audio_base64": audio_b64,
                    "audio_filename": "ref.wav"
                })
                resp.raise_for_status()
                clone_result = resp.json()
                voice_id = clone_result.get("voice_id", clone_result.get("id", ""))
                if not voice_id:
                    raise ValueError(f"clone-voice 返回异常: {clone_result}")
        finally:
            for f in [local_video, local_audio]:
                if os.path.exists(f):
                    os.remove(f)
        audio_url = None
        template_video_id = ""
        duration = 0.0
        credits = 0.0
    else:
        raise HTTPException(status_code=400,
            detail="必须提供以下之一: (1) template_id+voice_id 极速模式, "
                   "(2) input_audio_object_key+video_url 非极速模式, "
                   "(3) video_object_key 标准模式")

    # --- 语音合成（极速模式 / has_video_url 模式）---
    local_gen_audio = f"/tmp/generated_{task_id}.wav"
    try:
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(f"{TTS_BASE_URL}/synthesize", json={
                "voice": voice_id,
                "text": req.script_text
            })
            resp.raise_for_status()
            synth_result = resp.json()
            audio_b64 = synth_result.get("audio_base64", synth_result.get("audio", ""))
            if not audio_b64:
                raise ValueError(f"synthesize 返回异常: {synth_result}")

        import base64
        with open(local_gen_audio, 'wb') as f:
            f.write(base64.b64decode(audio_b64))

        # --- 算力计费 ---
        duration = get_audio_duration(local_gen_audio)
        credits = calc_credits(duration)

        # 检查余额
        with get_db() as db:
            user = db.execute("SELECT balance FROM users WHERE uid = ?", (req.uid,)).fetchone()
            if not user:
                raise HTTPException(status_code=404, detail="用户不存在")
            if user["balance"] < credits:
                raise HTTPException(status_code=400, detail=f"算力不足: 需要 {credits:.2f}, 余额 {user['balance']}")
            # 扣费
            new_balance = user["balance"] - credits
            db.execute("UPDATE users SET balance = ? WHERE uid = ?", (new_balance, req.uid))
            log_usage(req.uid, "clone_deduct", credits, user["balance"], new_balance,
                      f"数字人克隆: {duration:.1f}s * 0.035 = {credits:.2f}")

        # --- 上传音频到 MinIO ---
        audio_obj_key = f"audios/{task_id}.wav"
        mc.fput_object(MINIO_BUCKET, audio_obj_key, local_gen_audio, content_type="audio/wav")
        audio_url = f"{MINIO_PUBLIC_URL}/{MINIO_BUCKET}/{audio_obj_key}"

        # --- 获取视频 URL ---
        if has_video_url:
            # 直接用传入的 video_url 作为 templateVideoId
            template_video_id = req.video_url
        elif req.video_object_key:
            # 为预签名 URL 设置较长过期 (7天)
            template_video_id = mc.presigned_get_object(
                MINIO_BUCKET, req.video_object_key, expires=timedelta(seconds=604800)
            )
        else:
            template_video_id = ""

        # --- 调用 Kuhuyun API ---
        async with httpx.AsyncClient(timeout=30.0) as client:
            kuhu_resp = await client.post(
                "https://api.kuhuyun.com/api/ai/human123",
                data={
                    "key": KUHUYUN_API_KEY,
                    "type": "start",
                    "templateVideoId": template_video_id,
                    "templateId": req.template_id or "234741",
                    "inputAudioUrl": audio_url,
                    "callbackUrl": CALLBACK_URL
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"}
            )
            kuhu_result = kuhu_resp.json()
            kuhuyun_task_id = kuhu_result.get("data", {}).get("taskId", "") if isinstance(kuhu_result, dict) else ""

        # --- 入库 ---
        with get_db() as db:
            db.execute("""INSERT INTO clone_tasks
                (task_id, uid, video_object_key, template_id, voice_id, script_text, status, cost_credits, kuhuyun_task_id)
                VALUES (?, ?, ?, ?, ?, ?, 'processing', ?, ?)""",
                (task_id, req.uid, req.video_object_key,
                 req.template_id or "", voice_id, req.script_text, credits, kuhuyun_task_id))

        return {"code": 200, "data": {"task_id": task_id, "status": "processing", "kuhuyun_task_id": kuhuyun_task_id}}

    finally:
        if os.path.exists(local_gen_audio):
            os.remove(local_gen_audio)


@app.get("/api/v1/clone/task/{task_id}")
async def get_clone_task(task_id: str):
    """查询克隆任务状态"""
    with get_db() as db:
        row = db.execute("SELECT * FROM clone_tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="任务不存在")
        data = {
            "task_id": row["task_id"],
            "status": row["status"],
            "progress_msg": "已完成" if row["status"] == "completed" else
                            ("失败" if row["status"] == "failed" else "处理中..."),
            "result_video_url": row["result_video_url"],
            "template_id": row["template_id"],
            "voice_id": row["voice_id"],
            "cost_credits": row["cost_credits"]
        }
        if row["error_msg"]:
            data["error_msg"] = row["error_msg"]
        return {"code": 200, "data": data}


@app.get("/api/v1/clone/webhook/kuhuyun")
@app.post("/api/v1/clone/webhook/kuhuyun")
async def kuhuyun_webhook(
    status: str = Query(None),
    videoUrl: str = Query(None),
    video_url: str = Query(None),
    templateId: str = Query(None),
    template_id: str = Query(None),
    taskId: str = Query(None),
    task_id: str = Query(None),
    message: str = Query(None),
    msg: str = Query(None),
    body: dict = Body(None)
):
    """接收 Kuhuyun 渲染回调（支持 GET 和 POST）"""
    # GET 请求参数从 Query 获取，POST 请求参数从 Body 获取
    if body is not None:
        status = body.get("status", status or "")
        videoUrl = body.get("videoUrl", body.get("video_url", videoUrl or ""))
        templateId = body.get("templateId", body.get("template_id", templateId or ""))
        taskId = body.get("taskId", body.get("task_id", taskId or ""))
        message = body.get("message", body.get("msg", message or ""))
    else:
        videoUrl = videoUrl or video_url or ""
        templateId = templateId or template_id or ""
        taskId = taskId or task_id or ""
        message = message or msg or ""

    status = (status or "").upper()

    with get_db() as db:
        if taskId:
            row = db.execute("SELECT * FROM clone_tasks WHERE task_id = ?", (taskId,)).fetchone()
        else:
            row = db.execute("SELECT * FROM clone_tasks WHERE status = 'processing' ORDER BY created_at DESC LIMIT 1").fetchone()

        if not row:
            return {"code": 404, "msg": "task not found"}

        actual_task_id = row["task_id"]

        if status == "SUCCESS":
            db.execute("""UPDATE clone_tasks SET status = 'completed', result_video_url = ?, template_id = ?
                          WHERE task_id = ?""",
                       (videoUrl, templateId or row["template_id"], actual_task_id))
            # 清理临时音频 (MinIO 上的合成音频)
            try:
                mc = get_minio()
                audio_key = f"audios/{actual_task_id}.wav"
                mc.remove_object(MINIO_BUCKET, audio_key)
            except:
                pass
        else:
            # 失败: 退还算力
            error_msg = message or "渲染失败"
            db.execute("""UPDATE clone_tasks SET status = 'failed', error_msg = ? WHERE task_id = ?""",
                       (error_msg, actual_task_id))
            # 退还算力
            credits = row["cost_credits"]
            if credits > 0:
                user = db.execute("SELECT balance FROM users WHERE uid = ?", (row["uid"],)).fetchone()
                if user:
                    new_balance = user["balance"] + credits
                    db.execute("UPDATE users SET balance = ? WHERE uid = ?", (new_balance, row["uid"]))
                    log_usage(row["uid"], "clone_refund", credits, user["balance"], new_balance,
                              f"克隆任务失败退还: {actual_task_id}")

    return {"code": 200, "msg": "ok"}
