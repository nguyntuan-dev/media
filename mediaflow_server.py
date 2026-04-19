# ============================================================
#  MediaFlow — mediaflow_server.py
#  FastAPI + PostgreSQL + yt-dlp
#  Đã fix: TikTok MP4, download trigger, format handling
# ============================================================

from fastapi import FastAPI, HTTPException, Header, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel
from typing import Optional
from datetime import datetime, timezone
from collections import defaultdict
from sqlalchemy import create_engine, Column, Integer, String, DateTime, BigInteger, Text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import uuid, time, re, logging, os, yt_dlp
import requests , zipfile
# ============================================================
#  CẤU HÌNH — SỬA Ở ĐÂY
# ============================================================
DB_USER       = os.getenv("DB_USER",       "postgres")
DB_PASSWORD   = os.getenv("DB_PASSWORD",   "18112006")      
DB_HOST       = os.getenv("DB_HOST",       "localhost")
DB_PORT       = os.getenv("DB_PORT",       "5432")
DB_NAME       = os.getenv("DB_NAME",       "mediaflow")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "mediaflow-admin-2025")
DOWNLOAD_DIR  = os.getenv("DOWNLOAD_DIR",  "downloads")
PORT          = int(os.getenv("PORT",          "8080"))
IS_PRODUCTION = os.getenv("RAILWAY_ENVIRONMENT") is not None or os.getenv("PRODUCTION", "") == "true"
FRONTEND_URL  = os.getenv("FRONTEND_URL", "")

os.makedirs(DOWNLOAD_DIR, exist_ok=True)

# CORS: production chỉ cho phép domain thật, dev cho phép tất cả
_extra = [FRONTEND_URL] if FRONTEND_URL else []
CORS_ORIGINS  = _extra if IS_PRODUCTION else ["*"]

MAX_WRONG_KEY  = 10
BLOCK_SECONDS  = 3600
MAX_REQ_MINUTE = 30

# ============================================================
#  LOGGING
# ============================================================
logging.basicConfig(
    level   = logging.INFO,
    format  = "%(asctime)s [%(levelname)s] %(message)s",
    handlers= [logging.FileHandler("mediaflow.log"), logging.StreamHandler()]
)
log = logging.getLogger("mediaflow")

# Cảnh báo nếu dùng key mặc định trong production
if IS_PRODUCTION and ADMIN_API_KEY == "mediaflow-admin-2025":
    log.critical("[SECURITY] Đang dùng ADMIN_API_KEY mặc định! Thay bằng giá trị an toàn trong biến môi trường!")

# ============================================================
#  DATABASE
# ============================================================
DATABASE_URL = f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"

# Pool config: tránh "too many connections" trên host
engine = create_engine(
    DATABASE_URL,
    pool_size        = 5,
    max_overflow     = 10,
    pool_timeout     = 30,
    pool_recycle     = 1800,   # tái tạo connection sau 30 phút
    pool_pre_ping    = True,   # kiểm tra connection trước khi dùng
    connect_args     = {"connect_timeout": 10},
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
Base         = declarative_base()

class HistoryModel(Base):
    __tablename__ = "download_history"
    id         = Column(Integer,  primary_key=True, index=True)
    platform   = Column(String(20),  nullable=False)
    title      = Column(String(500), nullable=False)  # tăng lên 500 cho tên video dài
    quality    = Column(String(20),  nullable=False)
    format     = Column(String(20),  nullable=False)
    size       = Column(String(30),  default="~0 MB")
    source_url = Column(Text,        nullable=True)
    ip_address = Column(String(50),  nullable=True)
    created_at = Column(DateTime(timezone=True), default=datetime.utcnow)

class FileModel(Base):
    __tablename__ = "files"
    id           = Column(Integer,    primary_key=True, index=True)
    filename     = Column(String(300), nullable=False)
    file_size    = Column(BigInteger,  default=0)
    download_url = Column(Text,        nullable=True)
    platform     = Column(String(20),  nullable=True)
    format       = Column(String(20),  nullable=True)
    quality      = Column(String(20),  nullable=True)
    created_at   = Column(DateTime(timezone=True), default=datetime.utcnow)

# Tạo bảng nếu chưa tồn tại (graceful — không crash nếu DB chưa sẵn sàng)
try:
    Base.metadata.create_all(bind=engine)
except Exception as _db_err:
    import sys
    print(f"[DB WARNING] Không tạo được bảng: {_db_err}")
    print("[DB WARNING] Server vẫn chạy — kiểm tra biến môi trường DB_HOST / DB_PASSWORD")

# ============================================================
#  APP + RATE LIMITER
# ============================================================
limiter           = Limiter(key_func=get_remote_address)
wrong_key_tracker = defaultdict(lambda: {"count": 0, "blocked_until": 0})
request_tracker   = defaultdict(list)

app = FastAPI(title="MediaFlow API", version="2.4.1")
app.state.limiter = limiter

# Serve file tĩnh → /files/ten_file.mp4
app.mount("/files", StaticFiles(directory=DOWNLOAD_DIR), name="files")

# ============================================================
#  SERVE FRONTEND (HTML / CSS / JS) từ cùng server
#  → Truy cập: http://localhost:8080
# ============================================================
@app.get("/", include_in_schema=False)
async def serve_html():
    return FileResponse("mediaflow.html", media_type="text/html")

@app.get("/mediaflow.css", include_in_schema=False)
async def serve_css():
    return FileResponse("mediaflow.css", media_type="text/css")

@app.get("/mediaflow.js", include_in_schema=False)
async def serve_js():
    return FileResponse("mediaflow.js", media_type="application/javascript")

@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded):
    return JSONResponse(status_code=429, content={"detail": "Quá nhiều yêu cầu! Thử lại sau."})

# ── CORS ─────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    allow_origins     = CORS_ORIGINS,
    allow_methods     = ["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers     = ["*"],
    allow_credentials = False,
)

# ── Security Middleware ───────────────────────────────────────
class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        ip  = request.client.host
        now = time.time()
        t   = wrong_key_tracker[ip]

        if t["blocked_until"] > now:
            remaining = int(t["blocked_until"] - now)
            return JSONResponse(status_code=403, content={"detail": f"IP bị khóa. Thử lại sau {remaining}s."})

        request_tracker[ip] = [x for x in request_tracker[ip] if now - x < 60]
        if len(request_tracker[ip]) >= MAX_REQ_MINUTE:
            return JSONResponse(status_code=429, content={"detail": "Quá nhiều yêu cầu!"})
        request_tracker[ip].append(now)

        path = request.url.path
        for bad in ["/wp-admin", "/phpMyAdmin", "/.env", "/.git", "/etc/passwd"]:
            if path.startswith(bad):
                return JSONResponse(status_code=404, content={"detail": "Not found"})

        ua = request.headers.get("user-agent", "").lower()
        for bot in ["sqlmap", "nikto", "nmap", "masscan", "zgrab"]:
            if bot in ua:
                return JSONResponse(status_code=403, content={"detail": "Forbidden"})

        log.info(f"[REQ] {ip} {request.method} {path}")
        return await call_next(request)

app.add_middleware(SecurityMiddleware)

# ============================================================
#  DEPENDENCY
# ============================================================
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def verify_key(request: Request, x_api_key: str = Header(...)):
    ip  = request.client.host
    now = time.time()
    t   = wrong_key_tracker[ip]

    if t["blocked_until"] > now:
        raise HTTPException(403, "IP bị khóa!")

    if x_api_key != ADMIN_API_KEY:
        t["count"] += 1
        log.warning(f"[WRONG KEY] {ip} — lần {t['count']}/{MAX_WRONG_KEY}")
        if t["count"] >= MAX_WRONG_KEY:
            t["blocked_until"] = now + BLOCK_SECONDS
            t["count"] = 0
            raise HTTPException(403, f"IP bị khóa {BLOCK_SECONDS // 60} phút!")
        raise HTTPException(403, f"API key sai! Còn {MAX_WRONG_KEY - t['count']} lần.")

    t["count"]         = 0
    t["blocked_until"] = 0

# ============================================================
#  SCHEMAS
# ============================================================
class AnalyzeRequest(BaseModel):
    url:      str
    platform: Optional[str] = "unknown"

class DownloadRequest(BaseModel):
    url:      str
    platform: Optional[str] = "unknown"
    quality:  Optional[str] = "best"
    format:   Optional[str] = "MP4"

class ToolRequest(BaseModel):
    filePath: Optional[str] = ""

class ShareRequest(BaseModel):
    platform: Optional[str] = "copy"
    url:      Optional[str] = ""

class CloudRequest(BaseModel):
    filePath: Optional[str] = ""

# ============================================================
#  HELPERS
# ============================================================
def detect_platform(url: str) -> str:
    if "tiktok.com"   in url: return "tiktok"
    if "youtube.com"  in url: return "youtube"
    if "youtu.be"     in url: return "youtube"
    if "facebook.com" in url: return "facebook"
    if "fb.watch"     in url: return "facebook"
    return "unknown"

def validate_url(url: str) -> bool:
    """Kiểm tra URL hợp lệ: bắt đầu bằng http(s)://, không có khoảng trắng, < 2048 ký tự."""
    if not url or len(url.strip()) < 10 or len(url) > 2048:
        return False
    return bool(re.match(r'^https?://\S+', url.strip(), re.IGNORECASE))

def scan_safe(url: str) -> bool:
    bad = ["javascript:", "data:", "vbscript:", "../", "<script", "onerror="]
    return not any(b in url.lower() for b in bad)

def fmt_date(dt) -> str:
    return dt.strftime("%H:%M %d/%m/%Y") if dt else ""

def get_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For")
    return fwd.split(",")[0].strip() if fwd else request.client.host

# ============================================================
#  YT-DLP FORMAT — xử lý đúng từng nền tảng
# ============================================================
def get_ydl_opts(platform: str, quality: str, fmt: str, output_path: str) -> dict:
    fmt_lower = fmt.lower()
    is_audio  = quality == "Audio" or fmt_lower in ["mp3", "flac", "wav", "m4a"]

    # ── AUDIO (MP3, FLAC, WAV) ───────────────────────────────
    if is_audio:
        codec = fmt_lower if fmt_lower in ["mp3", "flac", "wav", "m4a"] else "mp3"
        return {
            "format":        "bestaudio/best",
            "outtmpl":       output_path,
            "noplaylist":    True,
            "quiet":         True,
            "no_warnings":   True,
            "postprocessors": [{
                "key":              "FFmpegExtractAudio",
                "preferredcodec":   codec,
                "preferredquality": "192",
            }],
        }

    # ── TIKTOK — không hỗ trợ chọn height cụ thể ────────────
    # TikTok chỉ có 1 độ phân giải duy nhất mỗi video
    if platform == "tiktok":
        return {
            "format":              "bestvideo+bestaudio/best",
            "outtmpl":             output_path,
            "noplaylist":          True,
            "quiet":               True,
            "no_warnings":         True,
            "merge_output_format": "mp4",
        }

    # ── YOUTUBE / FACEBOOK — chọn quality theo height ────────
    height_map = {"4K": 2160, "1080p": 1080, "720p": 720, "480p": 480, "best": 1080}
    height     = height_map.get(quality, 1080)

    # Xác định định dạng đầu ra (webm nếu yêu cầu, còn lại dùng mp4)
    out_fmt = "webm" if fmt_lower == "webm" else "mp4"

    if fmt_lower == "webm":
        fmt_selector = f"bestvideo[height<={height}][ext=webm]+bestaudio[ext=webm]/bestvideo[height<={height}]+bestaudio/best"
    else:
        fmt_selector = f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<={height}]+bestaudio/best"

    return {
        "format":              fmt_selector,
        "outtmpl":             output_path,
        "noplaylist":          True,
        "quiet":               True,
        "no_warnings":         True,
        "merge_output_format": out_fmt,
    }

# ============================================================
#  YT-DLP — Lấy thông tin video (không tải)
# ============================================================
def fetch_video_info(url: str) -> dict:
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        info     = ydl.extract_info(url, download=False)
        duration = info.get("duration", 0) or 0
        mins, secs = divmod(int(duration), 60)
        return {
            "title":     info.get("title", "Video"),
            "duration":  f"{mins}:{secs:02d}",
            "uploader":  info.get("uploader", ""),
            "thumbnail": info.get("thumbnail", ""),
            "platform":  info.get("extractor_key", "").lower(),
        }

# ============================================================
#  YT-DLP — Tải video thật
# ============================================================
def do_download(url: str, platform: str, quality: str, fmt: str, output_id: str) -> dict:
    import requests, zipfile

    output_path = os.path.join(DOWNLOAD_DIR, f"{output_id}.%(ext)s")

    # =====================================================
    # 🎯 TIKTOK HANDLE (video + photo)
    # =====================================================
    if platform == "tiktok":

        # 👉 CASE 1: link dạng /photo/ → dùng API ngoài
        if "/photo/" in url:
            files = download_tiktok_photo_api(url, output_id)

            # zip lại để frontend tải 1 file
            zip_name = f"{output_id}.zip"
            zip_path = os.path.join(DOWNLOAD_DIR, zip_name)

            with zipfile.ZipFile(zip_path, 'w') as zipf:
                for f in files:
                    zipf.write(os.path.join(DOWNLOAD_DIR, f), f)

            return {
                "filename": zip_name,
                "file_size": os.path.getsize(zip_path),
            }

        # 👉 CASE 2: thử yt-dlp (video hoặc slideshow cũ)
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
                info = ydl.extract_info(url, download=False)

            # 👉 nếu là slideshow kiểu cũ (có entries)
            if info.get("entries"):
                files = []

                headers = {
                    "User-Agent": "Mozilla/5.0",
                    "Referer": "https://www.tiktok.com/"
                }

                for i, entry in enumerate(info["entries"]):
                    img_url = entry.get("url")
                    if not img_url:
                        continue

                    r = requests.get(img_url, headers=headers, timeout=10)
                    if r.status_code != 200:
                        continue

                    filename = f"{output_id}_{i}.jpg"
                    path = os.path.join(DOWNLOAD_DIR, filename)

                    with open(path, "wb") as f:
                        f.write(r.content)

                    files.append(filename)

                # zip lại
                zip_name = f"{output_id}.zip"
                zip_path = os.path.join(DOWNLOAD_DIR, zip_name)

                with zipfile.ZipFile(zip_path, 'w') as zipf:
                    for f in files:
                        zipf.write(os.path.join(DOWNLOAD_DIR, f), f)

                return {
                    "filename": zip_name,
                    "file_size": os.path.getsize(zip_path),
                }

        except Exception as e:
            # 👉 fallback API nếu yt-dlp fail
            files = download_tiktok_photo_api(url, output_id)

            zip_name = f"{output_id}.zip"
            zip_path = os.path.join(DOWNLOAD_DIR, zip_name)

            with zipfile.ZipFile(zip_path, 'w') as zipf:
                for f in files:
                    zipf.write(os.path.join(DOWNLOAD_DIR, f), f)

            return {
                "filename": zip_name,
                "file_size": os.path.getsize(zip_path),
            }

    # =====================================================
    # 🎬 VIDEO NORMAL (YouTube, Facebook, TikTok video)
    # =====================================================
    opts = get_ydl_opts(platform, quality, fmt, output_path)

    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])

    # tìm file vừa tải
    for f in sorted(os.listdir(DOWNLOAD_DIR)):
        if f.startswith(output_id):
            full_path = os.path.join(DOWNLOAD_DIR, f)
            return {
                "filename": f,
                "file_size": os.path.getsize(full_path),
            }

    raise Exception("Không tìm thấy file sau khi tải!")
import subprocess
import os

def images_to_video(output_id, fps=1):
    input_pattern = os.path.join("downloads", f"{output_id}_%d.jpg")
    output_file = os.path.join("downloads", f"{output_id}.mp4")

    cmd = [
        "ffmpeg",
        "-y",
        "-r", str(fps),
        "-i", input_pattern,
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-vf", "scale=720:1280",
        output_file
    ]

    subprocess.run(cmd, check=True)

    return output_file

def download_tiktok_photo_api(url, output_id):
    import requests, os

    api = f"https://www.tikwm.com/api/?url={url}"

    res = requests.get(api, timeout=10).json()
    images = res.get("data", {}).get("images", [])

    if not images:
        raise Exception("Không lấy được ảnh từ TikTok API")

    headers = {
        "User-Agent": "Mozilla/5.0"
    }

    files = []

    for i, img_url in enumerate(images):
        r = requests.get(img_url, headers=headers, timeout=10)

        if r.status_code != 200:
            continue

        filename = f"{output_id}_{i}.jpg"
        path = os.path.join(DOWNLOAD_DIR, filename)

        with open(path, "wb") as f:
            f.write(r.content)

        files.append(filename)

    return files
# ============================================================
#  HEALTH
# ============================================================
@app.get("/api/health")
def health():
    return {
        "status":    "UP",
        "service":   "MediaFlow — FastAPI + PostgreSQL + yt-dlp",
        "version":   "2.4.1",
        "yt_dlp":    yt_dlp.version.__version__,
        "protected": True,
    }

# ============================================================
#  ANALYZE
# ============================================================
@app.post("/api/media/analyze")
@limiter.limit("20/minute")
def analyze(request: Request, req: AnalyzeRequest, _=Depends(verify_key)):
    url = (req.url or "").strip()
    if not url:
        log.warning("[ANALYZE 400] URL rỗng")
        raise HTTPException(400, "Vui lòng nhập URL!")
    if not validate_url(url):
        log.warning(f"[ANALYZE 400] URL không hợp lệ: {url[:80]}")
        raise HTTPException(400, "URL không hợp lệ! Hãy dùng link https:// từ TikTok, YouTube hoặc Facebook.")
    if not scan_safe(url):
        log.warning(f"[ANALYZE 400] URL không an toàn: {url[:80]}")
        raise HTTPException(400, "URL chứa nội dung không an toàn!")

    platform = detect_platform(url) if req.platform == "unknown" else req.platform
    log.info(f"[ANALYZE] {platform} ← {url[:60]}")

    try:
        info = fetch_video_info(url)
        return {
            "title":    info["title"],
            "meta":     f"{platform.capitalize()} · {info['duration']} · {info['uploader']}",
            "platform": platform,
            "thumbnail":info["thumbnail"],
            "safe":     True,
            "availableQualities": ["best", "1080p", "720p", "480p", "Audio"],
        }
    except Exception as e:
        log.error(f"[ANALYZE ERROR] {e}")
        return {
            "title":    "Video đã phát hiện",
            "meta":     f"{platform.capitalize()} · Sẵn sàng tải",
            "platform": platform,
            "safe":     True,
            "availableQualities": ["best", "1080p", "720p", "480p", "Audio"],
        }

# ============================================================
#  DOWNLOAD
# ============================================================
# Lưu token tạm thời để xác thực download (token → filename)
download_tokens: dict = {}

@app.post("/api/media/download")
@limiter.limit("10/minute")
def download(request: Request, req: DownloadRequest,
             db: Session = Depends(get_db), _=Depends(verify_key)):
    url = (req.url or "").strip()
    if not url:
        log.warning("[DOWNLOAD 400] URL rỗng")
        raise HTTPException(400, "Vui lòng nhập URL!")
    if not validate_url(url):
        log.warning(f"[DOWNLOAD 400] URL không hợp lệ: {url[:80]}")
        raise HTTPException(400, "URL không hợp lệ! Hãy dùng link https:// từ TikTok, YouTube hoặc Facebook.")
    if not scan_safe(url):
        log.warning(f"[DOWNLOAD 400] URL không an toàn: {url[:80]}")
        raise HTTPException(400, "URL chứa nội dung không an toàn!")

    platform  = detect_platform(url) if req.platform == "unknown" else req.platform
    output_id = f"{platform}_{uuid.uuid4().hex[:8]}"
    ip        = get_ip(request)

    log.info(f"[DOWNLOAD START] {ip} ← {platform} {req.quality} {req.format} ← {url[:60]}")

    try:
        result    = do_download(url, platform, req.quality, req.format, output_id)
        filename  = result["filename"]
        file_size = result["file_size"]
    except Exception as e:
        log.error(f"[DOWNLOAD ERROR] {e}")
        raise HTTPException(500, f"Tải thất bại: {str(e)}")

    # Lưu vào database
    try:
        db.add(FileModel(
            filename=filename, file_size=file_size,
            download_url=f"/files/{filename}",
            platform=platform, format=req.format, quality=req.quality,
        ))
        db.add(HistoryModel(
            platform=platform,
            title=f"{platform.capitalize()} — {filename}",
            quality=req.quality, format=req.format,
            size=f"{round(file_size / (1024 * 1024), 1)} MB",
            source_url=url, ip_address=ip,
        ))
        db.commit()
    except Exception as e:
        log.error(f"[DB ERROR] {e}")

    log.info(f"[DOWNLOAD OK] {filename} — {round(file_size/(1024*1024),1)} MB")

    # Tạo token 1 lần dùng để browser tải file không cần header
    dl_token = uuid.uuid4().hex
    download_tokens[dl_token] = filename

    return {
        "filename":    filename,
        "fileSize":    file_size,
        "sizeMB":      round(file_size / (1024 * 1024), 1),
        "downloadUrl": f"/api/download/{dl_token}",
        "token":       dl_token,
        "status":      "success",
    }

# ── Endpoint tải file về máy ─────────────────────────────────

@app.get("/api/download/{token}")
def serve_file(token: str):
    # Kiểm tra token hợp lệ
    filename = download_tokens.get(token)
    if not filename:
        raise HTTPException(403, "Link tải đã hết hạn hoặc không hợp lệ!")

    # Chặn path traversal
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(400, "Tên file không hợp lệ!")

    path = os.path.join(DOWNLOAD_DIR, filename)
    if not os.path.exists(path):
        raise HTTPException(404, "File không tồn tại!")

    # Xóa token sau khi dùng (1 lần duy nhất)
    del download_tokens[token]

    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ============================================================
#  HISTORY
# ============================================================
@app.get("/api/history")
def get_history(db: Session = Depends(get_db), _=Depends(verify_key)):
    items = db.query(HistoryModel).order_by(HistoryModel.created_at.desc()).limit(50).all()
    return [
        {"platform": h.platform, "title": h.title, "quality": h.quality,
         "format": h.format, "size": h.size, "date": fmt_date(h.created_at)}
        for h in items
    ]

@app.delete("/api/history/{hid}")
def delete_history(hid: int, db: Session = Depends(get_db), _=Depends(verify_key)):
    item = db.query(HistoryModel).filter(HistoryModel.id == hid).first()
    if not item: raise HTTPException(404, "Không tìm thấy!")
    db.delete(item); db.commit()
    return {"message": "Đã xóa!"}

# ============================================================
#  FILES
# ============================================================
@app.get("/api/files")
def get_files(db: Session = Depends(get_db), _=Depends(verify_key)):
    files = db.query(FileModel).order_by(FileModel.created_at.desc()).limit(50).all()
    return [
        {"id": f.id, "filename": f.filename, "fileSize": f.file_size,
         "downloadUrl": f.download_url, "platform": f.platform,
         "format": f.format, "quality": f.quality, "date": fmt_date(f.created_at)}
        for f in files
    ]

@app.delete("/api/files/{fid}")
def delete_file(fid: int, db: Session = Depends(get_db), _=Depends(verify_key)):
    f = db.query(FileModel).filter(FileModel.id == fid).first()
    if not f: raise HTTPException(404, "Không tìm thấy!")
    path = os.path.join(DOWNLOAD_DIR, f.filename)
    if os.path.exists(path): os.remove(path)
    db.delete(f); db.commit()
    return {"message": "Đã xóa!"}

# ============================================================
#  TOOLS
# ============================================================
TOOL_LABELS = {
    "MP3": "→ MP3",  "MP4": "→ MP4",   "FLAC": "→ FLAC", "WAV": "→ WAV",
    "JPG": "→ JPG",  "PNG": "→ PNG",   "WEBP": "→ WEBP",
    "removeWatermark": "Xóa Watermark", "resize": "Resize",
    "crop": "Crop",  "compress": "Nén ảnh", "gallery": "Tạo Gallery",
    "downloadSub": "Tải phụ đề",   "embedSub": "Nhúng phụ đề",
    "downloadThumb": "Tải Thumbnail",
    "saveFile": "Lưu file",        "renameFile": "Đổi tên",
    "deleteFile": "Xóa file",      "historyLog": "Lịch sử",
    "saveToDrive": "Google Drive", "saveToOneDrive": "OneDrive",
}

@app.post("/api/tools/{action}")
@limiter.limit("15/minute")
def use_tool(request: Request, action: str,
             req: ToolRequest = ToolRequest(), _=Depends(verify_key)):
    if action not in TOOL_LABELS:
        raise HTTPException(404, f"Tool không tồn tại: {action}")
    ext_map = {"MP3":"mp3","MP4":"mp4","FLAC":"flac","WAV":"wav","JPG":"jpg","PNG":"png","WEBP":"webp"}
    output  = req.filePath
    if action in ext_map and output:
        output = f"{output.rsplit('.', 1)[0]}.{ext_map[action]}"
    return {"action": action, "label": TOOL_LABELS[action],
            "output": output or f"output_{uuid.uuid4().hex[:6]}", "status": "success"}

# ============================================================
#  SHARE
# ============================================================
SHARE_BASE = {
    "facebook": "https://www.facebook.com/sharer/sharer.php?u=",
    "telegram": "https://t.me/share/url?url=",
    "zalo":     "https://zalo.me/share?u=",
}

@app.post("/api/share")
def share(req: ShareRequest, _=Depends(verify_key)):
    base = SHARE_BASE.get(req.platform, "")
    return {"shareUrl": f"{base}{req.url}" if base else req.url, "status": "success"}

@app.post("/api/share/link")
def generate_link(_=Depends(verify_key)):
    return {"link": f"https://mediaflow.app/share/{uuid.uuid4().hex[:10]}", "expiresIn": "24h"}

# ============================================================
#  CLOUD
# ============================================================
@app.post("/api/cloud/drive")
def save_to_drive(req: CloudRequest, _=Depends(verify_key)):
    return {"driveUrl": "https://drive.google.com", "status": "coming_soon"}

@app.post("/api/cloud/onedrive")
def save_to_onedrive(req: CloudRequest, _=Depends(verify_key)):
    return {"oneDriveUrl": "https://onedrive.live.com", "status": "coming_soon"}

# ============================================================
#  CHẠY
# ============================================================
if __name__ == "__main__":
    import uvicorn
    print("=" * 52)
    print("  MediaFlow Backend — FastAPI + yt-dlp")
    print(f"  Admin Key  : {ADMIN_API_KEY}")
    print(f"  Downloads  : ./{DOWNLOAD_DIR}/")
    print(f"  Mode       : {'PRODUCTION' if IS_PRODUCTION else 'DEVELOPMENT'}")
    print(f"  Frontend   : http://localhost:{PORT}        ← mở cái này")
    print(f"  API        : http://localhost:{PORT}/api")
    print(f"  Docs       : http://localhost:{PORT}/docs")
    print("=" * 52)
    uvicorn.run("mediaflow_server:app", host="0.0.0.0", port=PORT, reload=False)
