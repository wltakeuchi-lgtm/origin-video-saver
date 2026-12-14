"""ORIGIN Video Saver: save authorized YouTube streams without re-encoding."""
import os, re, time, secrets, shutil, tempfile, threading, hmac, base64
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from concurrent.futures import ThreadPoolExecutor
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
import yt_dlp

app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
root=Path(tempfile.gettempdir())/"origin-video-saver"
root.mkdir(exist_ok=True)
password=os.environ.get("SITE_PASSWORD","")
username=os.environ.get("SITE_USERNAME","admin")
max_bytes=int(os.environ.get("MAX_DOWNLOAD_BYTES","1073741824"))
jobs={}
lock=threading.RLock()
executor=ThreadPoolExecutor(max_workers=1)
class Input(BaseModel):
    url:str=Field(min_length=8,max_length=2048)
    quality:str="best"
    authorized:bool=False
def canonical(raw):
    p=urlparse(raw.strip())
    if p.scheme not in ("http","https") or p.username or p.password or p.port: raise ValueError("URLを確認してください")
    if p.hostname in ("youtube.com","www.youtube.com","m.youtube.com","music.youtube.com"):
        parts=p.path.strip("/").split("/")
        v=parse_qs(p.query).get("v",[""])[0] if p.path=="/watch" else parts[1] if len(parts)==2 and parts[0] in ("shorts","live","embed") else ""
    elif p.hostname=="youtu.be": v=p.path.strip("/")
    else: v=""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}",v): raise ValueError("単体のYouTube動画URLを指定してください")
    return "https://www.youtube.com/watch?v="+v,v
@app.middleware("http")
async def auth(request:Request,call_next):
    if request.url.path=="/health": return await call_next(request)
    if not password: return JSONResponse({"detail":"管理者がパスワードを設定するまで利用できません。"},503)
    try:
        a=request.headers.get("authorization","")
        if not a.startswith("Basic "): raise ValueError()
        u,p=base64.b64decode(a[6:],validate=True).decode().split(":",1)
        if hmac.compare_digest(u.encode(),username.encode()) and hmac.compare_digest(p.encode(),password.encode()): return await call_next(request)
    except (ValueError,UnicodeError): pass
    return JSONResponse({"detail":"認証が必要です。"},401,headers={"WWW-Authenticate":'Basic realm="ORIGIN PRIVATE"'})
@app.get("/health")
def health(): return {"status":"ok"}
def options(): return {"quiet":True,"no_warnings":True,"noplaylist":True,"socket_timeout":25,"retries":2}
def inspect(url):
    with yt_dlp.YoutubeDL({**options(),"skip_download":True}) as dl: d=dl.extract_info(url,download=False)
    if not d or d.get("is_live") or (d.get("duration") or 0)>14400: raise ValueError("この動画は対応していません")
    h=sorted({int(f["height"]) for f in d.get("formats",[]) if f.get("height") and f.get("vcodec") not in (None,"none")},reverse=True)
    return {"title":d.get("title",""),"channel":d.get("channel",""),"duration":d.get("duration"),"thumbnail":"https://i.ytimg.com/vi/"+d["id"]+"/hqdefault.jpg","resolutions":h,"max_resolution":h[0] if h else None}
@app.post("/api/info")
async def info(p:Input):
    try: return await run_in_threadpool(inspect,canonical(p.url)[0])
    except Exception: raise HTTPException(422,"動画情報を取得できません。URLやYouTube側のアクセス制限をご確認ください。")
def run(jid,url,vid,q):
    path=root/jid
    path.mkdir()
    def setjob(**kw):
        with lock: jobs[jid].update(kw)
    def progress(d):
        n=d.get("downloaded_bytes") or 0
        total=d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        if max(n,total)>max_bytes: raise ValueError("容量制限")
        if total: setjob(progress=min(95,round(n/total*85)),stage="映像・音声を取得中")
        if d.get("status")=="finished": setjob(stage="再圧縮せず結合中")
    try:
        setjob(status="downloading",stage="取得中")
        inspect(url)
        fmt="bv+ba/b" if q=="best" else f"bv[height<=?{q}]+ba/b[height<=?{q}]"
        with yt_dlp.YoutubeDL({**options(),"format":fmt,"merge_output_format":"mp4/mkv","outtmpl":str(path/"video.%(ext)s"),"max_filesize":max_bytes,"progress_hooks":[progress]}) as dl:
            d=dl.extract_info(url,download=True)
        out=max((x for x in path.iterdir() if x.suffix in (".mp4",".mkv",".webm")),key=lambda x:x.stat().st_size)
        if out.stat().st_size>max_bytes: raise ValueError("容量制限")
        name=re.sub(r'[^\w\- .ぁ-んァ-ヶ一-龠]','_',d.get("title") or vid)[:100]+out.suffix
        setjob(status="completed",stage="保存できます",progress=100,filepath=str(out),filename=name,download_url=f"/api/jobs/{jid}/file",finished=time.time())
    except Exception:
        setjob(status="failed",stage="取得失敗",error="動画の取得に失敗しました。容量・アクセス制限をご確認ください。",finished=time.time())
        shutil.rmtree(path,ignore_errors=True)
def cleanup():
    while True:
        time.sleep(60)
        with lock:
            for jid in list(jobs):
                if time.time()-jobs[jid].get("finished",time.time())>900:
                    jobs.pop(jid)
                    shutil.rmtree(root/jid,ignore_errors=True)
threading.Thread(target=cleanup,daemon=True).start()
@app.post("/api/jobs",status_code=202)
def start(p:Input):
    if not p.authorized: raise HTTPException(400,"利用許可をご確認ください")
    if p.quality not in ("best","4320","2160","1440","1080","720","480","360"): raise HTTPException(400,"画質を確認してください")
    try: url,vid=canonical(p.url)
    except ValueError as e: raise HTTPException(400,str(e))
    with lock:
        if any(j["status"] in ("queued","downloading","completed") for j in jobs.values()): raise HTTPException(429,"前の動画処理中、または保存期限内です")
        jid=secrets.token_urlsafe(18)
        jobs[jid]={"id":jid,"status":"queued","progress":0,"stage":"準備中"}
    executor.submit(run,jid,url,vid,p.quality)
    return jobs[jid]
@app.get("/api/jobs/{jid}")
def status(jid:str):
    with lock:
        if jid not in jobs: raise HTTPException(404,"処理が見つかりません")
        return {k:v for k,v in jobs[jid].items() if k not in ("filepath",)}
@app.get("/api/jobs/{jid}/file")
def file(jid:str):
    with lock:
        j=jobs.get(jid,{})
        if j.get("status")!="completed": raise HTTPException(404,"ファイルがありません")
        return FileResponse(j["filepath"],filename=j["filename"],media_type="application/octet-stream")
app.mount("/",StaticFiles(directory=Path(__file__).parent/"static",html=True),name="static")
