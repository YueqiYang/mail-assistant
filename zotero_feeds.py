"""Read local Zotero Feeds only. No Zotero writes, web requests, or library scanning."""
import json
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone
from hashlib import sha256


def detect_database(explicit=""):
    if explicit:
        path=Path(explicit).expanduser()
        return path/"zotero.sqlite" if path.is_dir() else path
    profiles=Path(os.environ.get("APPDATA",Path.home()/"AppData"/"Roaming"))/"Zotero"/"Zotero"/"Profiles"
    candidates=[]
    if profiles.exists():
        for prefs in sorted(profiles.glob("*/prefs.js")):
            text=prefs.read_text(encoding="utf-8",errors="replace")
            match=re.search(r'user_pref\("extensions\.zotero\.dataDir",\s*("(?:[^"\\]|\\.)*")\);',text)
            if match and re.search(r'user_pref\("extensions\.zotero\.useDataDir",\s*true\)',text):
                try:candidates.append(Path(json.loads(match.group(1)))/"zotero.sqlite")
                except ValueError:pass
    candidates.append(Path.home()/"Zotero"/"zotero.sqlite")
    return next((path for path in candidates if path.is_file()),candidates[-1])


def file_stamps(path):
    return [(str(p),p.stat().st_size,p.stat().st_mtime_ns) for p in (path,Path(str(path)+"-wal")) if p.exists()]


@contextmanager
def readonly_database(path):
    path=Path(path).resolve()
    if not path.is_file():raise RuntimeError("未找到 Zotero 数据库，请在设置中填写 Zotero 数据目录或 zotero.sqlite 路径。")
    # Zotero can hold an exclusive connection; copy a stable database/WAL pair.
    # Copies are temporary, verified before use, and removed after the reader closes.
    with tempfile.TemporaryDirectory(prefix="mail-assistant-zotero-") as directory:
        target=Path(directory)/"zotero.sqlite"
        for attempt in range(3):
            before=file_stamps(path)
            for suffix in ("","-wal"):
                source=Path(str(path)+suffix);destination=Path(str(target)+suffix)
                if source.exists():shutil.copyfile(source,destination)
                elif destination.exists():destination.unlink()
            if before==file_stamps(path):break
        else:raise RuntimeError("Zotero 正在更新数据，本次未能取得稳定快照，请稍后重试。")
        connection=None
        try:
            connection=sqlite3.connect(target.as_uri()+"?mode=ro",uri=True,timeout=2)
            connection.row_factory=sqlite3.Row
            connection.execute("PRAGMA query_only=ON")
            if connection.execute("PRAGMA quick_check").fetchone()[0]!="ok":
                raise RuntimeError("Zotero 数据快照校验未通过，请稍后重试。")
            yield connection
        except sqlite3.Error as exc:
            raise RuntimeError("无法读取 Zotero Feeds，请检查数据目录和数据库可用性。") from exc
        finally:
            if connection is not None:connection.close()


def read_feeds(path,start,end,skip_ids=(),check=None):
    path=Path(path).resolve();identity=sha256(str(path).casefold().encode()).hexdigest()[:16]
    skipped=set(skip_ids);result=[];counts={"feeds":0,"recent":0,"cached":0}
    with readonly_database(path) as db:
        counts["feeds"]=db.execute("SELECT COUNT(*) FROM feeds").fetchone()[0]
        # Zotero's dateAdded is a UTC local-ingestion timestamp, not publication date.
        lower=start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        upper=end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        rows=db.execute("SELECT i.itemID,i.libraryID,i.key,i.dateAdded,f.name FROM items i JOIN feedItems fi ON fi.itemID=i.itemID JOIN feeds f ON f.libraryID=i.libraryID WHERE i.dateAdded>=? AND i.dateAdded<=? ORDER BY i.dateAdded,i.itemID",(lower,upper)).fetchall()
        for row in rows:
            if check:check()
            ident=f"zotero:{identity}:{row['libraryID']}:{row['key']}"
            counts["recent"]+=1
            if ident in skipped:
                counts["cached"]+=1
                continue
            fields=dict(db.execute("SELECT f.fieldName,v.value FROM itemData d JOIN fieldsCombined f ON f.fieldID=d.fieldID JOIN itemDataValues v ON v.valueID=d.valueID WHERE d.itemID=?",(row["itemID"],)).fetchall())
            title=fields.get("title","")
            if not title:continue
            creators=db.execute("SELECT c.firstName,c.lastName,c.fieldMode FROM itemCreators ic JOIN creators c ON c.creatorID=ic.creatorID JOIN creatorTypes t ON t.creatorTypeID=ic.creatorTypeID WHERE ic.itemID=? AND t.creatorType='author' ORDER BY ic.orderIndex",(row["itemID"],)).fetchall()
            authors=[" ".join(str(part or "").strip() for part in (person["firstName"],person["lastName"]) if str(part or "").strip()) for person in creators]
            result.append({"id":ident,"title":title,"authors":authors,"journal":fields.get("publicationTitle", "") or ("bioRxiv" if re.match(r"^bioRxiv\b",row["name"],re.I) else ""),"feed_name":row["name"],"abstract":fields.get("abstractNote", ""),"url":fields.get("url", ""),"doi":fields.get("DOI", ""),"added_at":datetime.fromisoformat(row["dateAdded"]).replace(tzinfo=timezone.utc).isoformat(),"item_key":row["key"],"library_id":row["libraryID"]})
    return result,counts


def as_subscription(item):
    from literature import clean_link, public_https
    url=clean_link(item["url"]) if item["url"] else ""
    if not url and item["doi"]:
        candidate="https://doi.org/"+item["doi"].removeprefix("https://doi.org/")
        if public_https(candidate):url=candidate
    body=item["title"]+"\nAuthors: "+"; ".join(item["authors"])+"\nJournal: "+item["journal"]+"\n"+item["abstract"]
    mail={"message_id":item["id"],"thread_id":item["id"],"subject":item["title"],"from":"Zotero Feeds · "+item["feed_name"],"received_at":item["added_at"],"family":"Zotero Feeds","body":body,"zotero_item":item,"links":[{"id":"0" if url else "mail_only","url":url,"anchor":item["title"],"context":body}]}
    return {"id":item["id"],"threadId":item["id"],"source_type":"zotero"},mail
