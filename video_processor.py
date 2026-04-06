import os
import uuid
import subprocess
from fastapi import APIRouter, UploadFile, File, HTTPException
from minio import Minio
import httpx

router = APIRouter()

mc = Minio(
    "127.0.0.1:9000",
    access_key="minioadmin",
    secret_key="minioadmin123",
    secure=False
)
BUCKET = "nexusai"
PUBLIC_URL = os.getenv("MINIO_PUBLIC_URL", "https://ai.aigenhub.xyz")

@router.post("/api/v1/process/video-to-audio")
async def video_to_audio(file: UploadFile = File(...)):
    video_id = f"videos/{uuid.uuid4().hex}_{file.filename}"
    local_video = f"/tmp/{uuid.uuid4().hex}_video.mp4"
    local_audio = f"/tmp/{uuid.uuid4().hex}_audio.wav"
    
    try:
        content = await file.read()
        with open(local_video, "wb") as f:
            f.write(content)
        
        # Python 3.6 compatible: use stdout/stderr instead of capture_output
        result = subprocess.run([
            "ffmpeg", "-y", "-i", local_video,
            "-t", "40",
            "-vn",
            "-acodec", "pcm_s16le",
            "-ar", "16000",
            "-ac", "1",
            local_audio
        ], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode != 0:
            raise Exception(result.stderr.decode('utf-8', errors='ignore'))
        
        video_url = f"{PUBLIC_URL}/{BUCKET}/{video_id}"
        mc.fput_object(BUCKET, video_id, local_video, content_type="video/mp4")
        
        audio_id = f"audios/{uuid.uuid4().hex}.wav"
        audio_url = f"{PUBLIC_URL}/{BUCKET}/{audio_id}"
        mc.fput_object(BUCKET, audio_id, local_audio, content_type="audio/wav")
        
        return {
            "code": 200,
            "data": {
                "video_url": video_url,
                "audio_url": audio_url
            }
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        for f in [local_video, local_audio]:
            if os.path.exists(f):
                os.remove(f)
