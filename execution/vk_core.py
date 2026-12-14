"""Private, per-account VK message operations shared by CLI, TUI and MCP."""
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler, Request

from vk_index import Index

ROOT = Path(__file__).resolve().parents[1]
DATA = Path.home() / "Library/Application Support/vk-messenger-mcp"
EXE = ROOT / "execution/bridge/bin/Release/net10.0/vkmsg-bridge"
_LOCK = threading.RLock()
LAST = 0.0
SERVICE_ERRORS = {
    "login_required":"Нужен ручной вход через vkmsg login.",
    "login_incomplete":"ВК не подтвердил вход в отведённое время.",
    "expired":"Сессия истекла. Выполните vkmsg login.",
    "macos_keychain":"Связка ключей macOS недоступна.",
    "different_account":"Аккаунт изменился. Операция отменена.",
    "account_not_verified":"Не удалось установить аккаунт ВК.",
    "invalid_peer":"Укажи числовой идентификатор диалога.",
    "history_empty":"История пуста или недоступна.",
}

class VkError(Exception):
    pass


def _positive(value, peer=False):
    if type(value) is not int or value == 0 or value > 2**31-1 or value < (-2**31 if peer else 1):
        raise VkError("Нужен корректный числовой идентификатор.")
    return value


def _page(limit, offset=0):
    if type(limit) is not int or not 1<=limit<=200 or type(offset) is not int or offset<0:
        raise VkError("Размер страницы 1–200, смещение от нуля.")


def _private(path):
    if path.is_symlink():
        raise VkError("Вместо закрытого каталога обнаружена символическая ссылка.")
    path.mkdir(mode=0o700,parents=True,exist_ok=True)
    if path.stat().st_uid!=os.getuid():
        raise VkError("Каталог другого пользователя.")
    path.chmod(0o700)
    return path


@contextmanager
def _lock():
    with _LOCK:
        with (_private(DATA)/"session.lock").open("a") as out:
            fcntl.flock(out,fcntl.LOCK_EX)
            yield


def _bridge(mode="rpc", **payload):
    global LAST
    if mode not in ("rpc","login","logout","status","probe"):
        raise VkError("Неизвестная операция.")
    env={key:os.environ[key] for key in ("HOME","PATH","USER","LOGNAME","TMPDIR","LANG","LC_ALL") if key in os.environ}
    env.update(DOTNET_ROOT=str(ROOT/".runtime"),DOTNET_CLI_TELEMETRY_OPTOUT="1")
    with _lock():
        time.sleep(max(0,min(.4,.4+LAST-time.monotonic())))
        try:
            proc=subprocess.run([EXE,mode],input=json.dumps(payload).encode(),
                                stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                timeout=740 if mode=="login" else 610 if payload.get("op")=="send" else 90,env=env)
            result=json.loads(proc.stdout)
        except (OSError,ValueError,subprocess.TimeoutExpired):
            raise VkError("Нет подтверждения от локального клиента ВК.") from None
        finally:
            LAST=time.monotonic()
    if not result.get("ok"):
        kind=result.get("error")
        message=SERVICE_ERRORS.get(kind,"Ошибка ВК" if kind=="vk_api" else "Ошибка клиента ВК")
        code=result.get("code")
        if isinstance(code,int):
            message+=f" (код {code})"
        elif kind not in SERVICE_ERRORS and re.fullmatch(r"[a-zA-Z_]{1,60}",str(kind)):
            message+=f" ({kind})"
        raise VkError(message)
    return result


def _read(op,**kw):
    return _bridge(op=op,**kw)["data"]


def _users(data):
    names={p["id"]: (" ".join((p.get("first_name",""),p.get("last_name","")))).strip()
           for p in (data.get("profiles") or []) if p.get("id")}
    names.update({-p["id"]:p.get("name","") for p in (data.get("groups") or []) if p.get("id")})
    return names


def _chats(limit=50,offset=0):
    _page(limit,offset)
    data=_read("chats",limit=limit,offset=offset)
    names=_users(data)
    result=[]
    for item in data["items"]:
        chat=item["conversation"]
        peer=chat["peer"]["id"]
        result.append(dict(peer_id=peer,title=chat.get("chat_settings",{}).get("title") or names.get(peer) or str(peer),
                           type=chat["peer"]["type"],unread=chat.get("unread_count",0)))
    return dict(items=result,total=data["count"])


def _clean(text):
    text=re.sub(r'(?i)https?://(?:www\.)?vk\.(?:me|com|ru)/(?:join|invite)/\S+','[приглашение скрыто]',text or "")
    return re.sub(r'(?i)https?://\S*[?&\x23](?:access_token|key|token|password|signature|sig)=\S+', '[приватная ссылка]',text)


def _attachment(a, peer, key, pos):
    kind=a["type"]
    x=a.get(kind) or {}
    identity=x.get("id",0)
    name=x.get("title") or x.get("name") or ""
    if kind=="photo": name=f"photo-{identity}.jpg"
    if kind=="audio_message": name=f"voice-{identity}.ogg"
    if kind=="video": name=(name or f"video-{identity}").removesuffix(".mp4")+".mp4"
    if kind=="link": name=name or x.get("url","")
    item=dict(type=kind,name=_clean(name or kind),size=x.get("size",0),
              ref=f"{peer}:{key}:{pos}:{identity}" if key and kind in ("doc","photo","video","audio_message") else "")
    if kind=="link": item["url"]=_clean(x.get("url"))
    if kind in ("wall","photo") and x.get("text"): item["caption"]=_clean(x["text"])
    if x.get("is_unsafe"): item["unsafe"]=True
    return item


def _message(m, peer, names, depth=0):
    if depth==0 and m.get("peer_id")!=peer:
        raise VkError("ВК вернул сообщение другого диалога.")
    who=m.get("from_id",0)
    cmid=m.get("conversation_message_id",0)
    mid=m.get("id",0)
    key=(cmid or -mid) if depth==0 else 0
    date=datetime.fromtimestamp(m["date"],timezone.utc).isoformat() if m.get("date") else ""
    files=[_attachment(a,peer,key,i) for i,a in enumerate(m.get("attachments") or [])]
    text=_clean(m.get("text"))
    for item in files:
        context=item.get("url") or item.get("caption")
        if context and context not in text: text=(text+"\n"+context).strip()
    out=dict(id=mid,cmid=cmid,peer_id=peer,date=date,from_id=who,sender=names.get(who) or str(who),
             out=bool(m.get("out")),text=text,attachments=files)
    if m.get("action"):
        out["action"]=m["action"].get("type")
        if not text: out["text"]=f'[{out["action"]}]'
    if depth<3:
        for label, field, children in (("Ответ","reply",[m.get("reply_message")]),("Переслано","forwarded",m.get("fwd_messages",[]))):
            context=[_message(c,peer,names,depth+1) for c in children or [] if c]
            if context:
                out[field]=context
                out["text"]+="".join("\n["+label+"] "+c["text"] for c in context if c["text"])
    return out


def _history(peer,limit=40,offset=0,owner=0):
    _page(limit,offset)
    data=_read("history",peer=_positive(peer,True),limit=limit,offset=offset,owner=owner)
    names=_users(data)
    # This API may omit names on the history endpoint. Resolve only the authors
    # already visible on this page and skip the extra request for bulk exports.
    if not owner and not names and peer>2_000_000_000 and len(data["items"])>1:
        sample={}
        for m in data["items"]:
            if m.get("peer_id")==peer and m.get("conversation_message_id") and not m.get("out"):
                sample.setdefault(m.get("from_id"),m["conversation_message_id"])
        if sample:
            try: names=_users(_read("authors",peer=peer,ids_input=list(sample.values())[:100]))
            except VkError: pass
    return dict(items=[_message(m,peer,names) for m in data["items"]],total=data["count"])


def _pinned(peer,owner=0):
    data=_read("pinned",peer=_positive(peer,True),owner=owner)
    chat=data["items"][0]
    if chat["peer"]["id"]!=peer: raise VkError("ВК вернул другой диалог.")
    settings=chat.get("chat_settings",{})
    pin=settings.get("pinned_message") or chat.get("pinned_message")
    items=[_message(pin,peer,_users(data))] if pin else []
    count=settings.get("pinned_messages_count",len(items))
    return dict(items=items,total=count,complete=count==len(items))


def _updates(peer,after,limit=50):
    _page(limit)
    if type(after) is not int or after<0: raise VkError("Неверное значение after.")
    offset=0
    seen={}
    while True:
        page=_history(peer,min(200,max(20,limit)),offset)
        items=page["items"]
        for item in items:
            if item["cmid"]>after: seen[item["cmid"]]=item
        offset+=len(items)
        if not items or offset>=page["total"] or min(m["cmid"] for m in items)<=after: break
    ordered=[seen[k] for k in sorted(seen)[:limit]]
    return dict(items=ordered,next=ordered[-1]["cmid"] if ordered else after,has_more=len(seen)>len(ordered))


def _sync(op,peer=None,peers=None,**kwargs):
    chats=[peer] if op=="export" else list(dict.fromkeys(peers or []))
    if not chats: raise VkError("Выбери хотя бы один диалог.")
    for p in chats: _positive(p,True)
    owner=_bridge("status")["owner"]
    folder=_private(DATA/str(owner))
    with (folder/"index.lock").open("a") as guard:
        fcntl.flock(guard,fcntl.LOCK_EX)
        return _indexed(op,chats,owner,folder,kwargs)


def _indexed(op,chats,owner,folder,kwargs):
    db=Index(folder)
    try:
        stats=[]
        for p in chats:
            fresh=folder/f"synced-{p}"
            if op!="export" and fresh.exists() and 0<=time.time()-fresh.stat().st_mtime<300:
                check=db.db.execute("SELECT expected FROM state WHERE peer=? AND complete=1",(p,)).fetchone()
                if check:
                    last=_history(p,1,0,owner)
                    previous=db.db.execute("SELECT body FROM messages WHERE peer=? ORDER BY date DESC,rowid LIMIT 1",(p,)).fetchone()
                    if last["total"]==check[0] and (not check[0] or (previous and last["items"]==[json.loads(previous[0])])):
                        stats.append(dict(peer=p,count=check[0],total=check[0],complete=True,cached=True))
                        continue
            stats.append(db.sync(p,lambda off,n: _history(p,n,off,owner)))
            fresh.touch(mode=0o600)
        if op=="export":
            peer=chats[0]
            record=db.export(peer)
            dest=Path(record["manifest"])
            manifest=json.loads(dest.read_bytes())
            manifest["scope"]="history counter, pinned messages stored separately"
            if peer>2_000_000_000:
                try:
                    pins=_pinned(peer,owner=owner)
                    pp=dest.with_name("pinned.json")
                    with pp.open("x",encoding="utf-8") as out:
                        os.fchmod(out.fileno(),0o600)
                        json.dump(pins,out,ensure_ascii=False,indent=2)
                        out.write("\n")
                    manifest.update(pinned=pp.name,pinned_sha256=hashlib.sha256(pp.read_bytes()).hexdigest(),
                                    pinned_complete=pins["complete"])
                    record["pinned"]=str(pp)
                except VkError:
                    manifest["pinned_complete"]=False
                    record["pinned_error"]=True
            dest.write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
            return record
        result=getattr(db,op)(chats,**kwargs)
        result["sync"]=stats
        return result
    finally:
        db.close()


def _send(peer,text="",files=None,reply=None,as_document=False,source=None,ids=None,request_id=""):
    _positive(peer,True)
    if not isinstance(text,str) or not isinstance(files or [],list) or not isinstance(ids or [],list):
        raise VkError("Некорректное сообщение.")
    if not (text.strip() or files or ids) or len(files or [])>10:
        raise VkError("Нужен текст или вложения, до 10 файлов.")
    if reply is not None: _positive(reply)
    if source is not None or ids:
        _positive(source,True)
        if not ids or len(ids)>100 or reply: raise VkError("Укажи от 1 до 100 сообщений для пересылки.")
        for mid in ids: _positive(mid)
    paths=[]
    fingerprints=[]
    for name in files or []:
        file=Path(name).expanduser().absolute()
        if not file.is_file() or file.is_symlink() or file.resolve().is_relative_to(DATA.resolve()):
            raise VkError("Укажи обычный файл за пределами служебного каталога vkmsg.")
        with file.open("rb") as stream:
            fingerprints.append(hashlib.file_digest(stream,"sha256").hexdigest())
        paths.append(str(file))
    owner=_bridge("status")["owner"]
    key=request_id or secrets.token_hex(16)
    if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}",key): raise VkError("Используй простой request_id до 128 знаков.")
    ref=hashlib.sha256(key.encode()).hexdigest()
    payload=dict(owner=owner,peer=peer,text=text,files_input=paths,reply=reply or 0,as_document=as_document,
                 source=source or 0,ids_input=ids or [])
    digest=hashlib.sha256(json.dumps([payload,fingerprints]).encode()).hexdigest()
    if reply or ids:
        for mid in ([reply] if reply else ids):
            chat=peer if reply else source
            checked=_read("one",peer=chat,message=mid,owner=owner).get("items",[])
            if len(checked)!=1 or checked[0].get("peer_id")!=chat or checked[0].get("conversation_message_id")!=mid:
                raise VkError("ВК не подтвердил номер сообщения в исходной беседе.")
    ledger=sqlite3.connect(_private(DATA/str(owner))/"outbox.sqlite",timeout=8)
    try:
        ledger.execute("CREATE TABLE IF NOT EXISTS sends (ref TEXT PRIMARY KEY,digest TEXT NOT NULL,stamp INTEGER NOT NULL UNIQUE,sent INTEGER)")
        ledger.execute("BEGIN IMMEDIATE")
        row=ledger.execute("SELECT digest,sent FROM sends WHERE ref=?",(ref,)).fetchone()
        if row:
            if row[0]!=digest: raise VkError("Этот request_id уже использован для другого сообщения.")
            if not row[1]: raise VkError("Отправка уже начата. Проверь историю перед повтором.")
            return dict(id=row[1],peer_id=peer,request_id=key,duplicate=True)
        stamp=secrets.randbelow(2**31-1)+1
        while ledger.execute("SELECT 1 FROM sends WHERE stamp=?",(stamp,)).fetchone():
            stamp=secrets.randbelow(2**31-1)+1
        ledger.execute("INSERT INTO sends VALUES(?,?,?,NULL)",(ref,digest,stamp))
        ledger.commit()
        try:
            result=_bridge(op="send",dedupe=stamp,**payload)
            if not result.get("id"): raise VkError("Не получен ID.")
        except VkError as exc:
            raise VkError(f"{exc} Отправка не подтверждена. request_id={key}. Перед повтором проверь историю.") from None
        ledger.execute("UPDATE sends SET sent=? WHERE ref=?",(result["id"],ref))
        ledger.commit()
        return dict(id=result["id"],peer_id=peer,request_id=key,duplicate=False)
    finally:
        ledger.close()


def _download_url(value):
    parsed=urlsplit(value)
    host=(parsed.hostname or "").rstrip(".").lower()
    if (parsed.scheme!="https" or parsed.username is not None or parsed.port not in (443,None)
        or not any(host==base or host.endswith("."+base) for base in
                   ("vk.ru","vk.com","userapi.com","vkuserphoto.ru","vkuserphoto.com","vkuseraudio.ru","vkuseraudio.net","vkuseraudio.com","vk-cdn.net","vk-cdn.ru","vkuser.net","vkvideo.ru","vkcdn.ru","vkvd.net"))):
        raise VkError("Источник файла не подтверждён как сервер ВК.")
    return value


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        return super().redirect_request(req,fp,code,msg,headers,_download_url(urljoin(req.full_url,newurl)))


def _urls(kind,info):
    if kind=="photo":
        return [s["url"] for s in sorted([info.get("orig_photo") or {}]+(info.get("sizes") or []),
            key=lambda s:s.get("width",0)*s.get("height",0),reverse=True) if s.get("url")]
    if kind=="audio_message": return [info.get("link_ogg"),info.get("link_mp3")]
    if kind=="video":
        return [v for k,v in sorted((info.get("files") or {}).items(),
                key=lambda kv:int(kv[0][4:]) if re.fullmatch("mp4_[0-9]+",kv[0]) else 0, reverse=True)
                if re.fullmatch("mp4_[0-9]+",k)]
    if kind=="doc": return [info.get("url"),info.get("private_url")]
    return []


def _download(ref,dest=""):
    match=re.fullmatch(r"(-?\d{1,10}):(-?\d{1,10}):(\d{1,3}):(-?\d{1,20})",ref)
    if not match: raise VkError("Используй ref из списка вложений.")
    peer,key,pos,identity=map(int,match.groups())
    data=_read("one" if key>0 else "byid",peer=_positive(peer,True),message=_positive(abs(key)))
    items=data.get("items") or []
    if len(items)!=1 or items[0].get("peer_id")!=peer or items[0].get("conversation_message_id" if key>0 else "id")!=abs(key):
        raise VkError("ВК не подтвердил сообщение с этим вложением.")
    files=items[0].get("attachments") or []
    if pos>=len(files) or _attachment(files[pos],peer,key,pos)["ref"]!=ref:
        raise VkError("Вложение изменилось или удалено.")
    att=files[pos]
    meta=_attachment(att,peer,key,pos)
    if meta.get("unsafe"): raise VkError("ВК пометил файл как небезопасный.")
    folder=Path(dest).expanduser().absolute() if dest else Path.home()/"Downloads/vkmsg"
    if folder.is_symlink(): raise VkError("Укажи каталог без символической ссылки.")
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    name=re.sub(r'[\x00-\x1f\x7f/\\:\u202a-\u202e\u2066-\u2069]','_',meta["name"]).strip(". ") or "file"
    if len(name.encode())>210: name=str(identity)+Path(name).suffix[:16]
    target=folder/name
    if target.exists() or target.is_symlink():
        target=folder/(target.stem+f"-{secrets.token_hex(4)}"+target.suffix)
    kind=att["type"]
    urls=list(dict.fromkeys(u for u in _urls(kind,att[kind]) if u))
    if not urls: raise VkError("ВК не предоставил прямой файл для этого вложения.")
    opener=build_opener(ProxyHandler({}),_Redirects())
    for url in urls:
        part=folder/(".vkmsg-"+secrets.token_hex(12)+".part")
        try:
            req=Request(_download_url(url),headers={"User-Agent":"vkmsg/0.1"})
            with opener.open(req,timeout=45) as src:
                if src.headers.get_content_type() in ("text/html","application/xhtml+xml"): continue
                ext={"image/png":".png","image/jpeg":".jpg","image/webp":".webp","image/gif":".gif",
                     "audio/mpeg":".mp3","audio/ogg":".ogg","audio/mp4":".m4a"}.get(src.headers.get_content_type())
                if ext and kind in ("photo","audio_message"):
                    target=target.with_suffix(ext)
                    if target.exists() or target.is_symlink():
                        target=folder/(target.stem+f"-{secrets.token_hex(4)}"+ext)
                total=0
                sha=hashlib.sha256()
                with part.open("xb") as out:
                    os.fchmod(out.fileno(),0o600)
                    while chunk:=src.read(1024**2):
                        if total==0 and chunk.lstrip().lower().startswith((b"<!doctype html",b"<html")):
                            raise VkError("ВК вернул страницу вместо файла.")
                        total+=len(chunk)
                        if total>2*1024**3: raise VkError("Файл больше 2 ГиБ.")
                        out.write(chunk)
                        sha.update(chunk)
                if not total or (kind=="doc" and meta.get("size") and meta["size"]!=total): continue
                if src.headers.get("Content-Length") and int(src.headers["Content-Length"])!=total: continue
                os.link(part,target)
                return dict(path=str(target),size=total,sha256=sha.hexdigest())
        except (HTTPError,URLError,TimeoutError): continue
        finally:
            part.unlink(missing_ok=True)
    raise VkError("ВК не отдал файл целиком по доступным ссылкам.")


def call(op,**kwargs):
    try:
        if op=="probe": return _bridge(op,peer=_positive(kwargs.get("peer"),True))
        if op in ("status","login","logout"): return _bridge(op)
        if op in ("files","search","export"): return _sync(op,**kwargs)
        if op=="forward" and not kwargs.get("ids"): raise VkError("Нужны ID сообщений для пересылки.")
        fn={"history":_history,"pinned":_pinned,"chats":_chats,"updates":_updates,
            "download":_download,"send":_send,"forward":_send}.get(op)
        if fn is None: raise VkError("Неизвестная операция.")
        return fn(**kwargs)
    except VkError: raise
    except (ValueError,OSError,TypeError,KeyError,IndexError,sqlite3.Error,OverflowError):
        raise VkError("Не удалось обработать параметры, ответ ВК или локальные данные.") from None
