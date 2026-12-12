"""JMComic core: no downloader mutation, global image capture or self-proxy."""
import hashlib
import io
import math
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlsplit

from flask import copy_current_request_context, has_request_context, jsonify, request
from jmcomic import JmImageTool, JmModuleConfig, JmOption
from PIL import Image
from runtime import create_app, ApiError, public_url, memoize, download, serve

app = create_app(__name__)

# 库内置的 API 域名常年成片失效，而冷启动时去域名服务器拉新列表又经常超时。
# 这里自己持有候选域名：JM_DOMAINS 优先，其次库更新出来的列表，最后是内置回退。
FALLBACK_DOMAINS = [host.strip() for host in os.environ.get(
    "JM_FALLBACK_DOMAINS",
    "www.cdnbtd.cc,www.cdngwc.net,www.cdnutc.cc,www.cdngwc.club",
).split(",") if host.strip()]

# 默认关闭库的自动更新域名：它会阻塞首个请求最多两个超时，失败后还会把
# “已尝试”标记永久写入进程，导致整个实例此后一直打不通。只在域名全挂时按冷却手动触发。
JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN = False

DOMAIN_RENEW_SECONDS = float(os.environ.get("JM_DOMAIN_RENEW_SECONDS", "60"))
_domain_lock, _domain_renewed_at = threading.Lock(), 0.0


def env_int(name, default, low=0):
    try:
        return max(low, int(os.environ.get(name, default)))
    except ValueError:
        return default


def env_float(name, default, low=0.1):
    try:
        return max(low, float(os.environ.get(name, default)))
    except ValueError:
        return default


def candidate_domains():
    updated = JmModuleConfig.DOMAIN_API_UPDATED_LIST
    if isinstance(updated, list) and updated:
        return list(updated)[:3]
    explicit = [host.strip() for host in (os.environ.get("JM_DOMAINS") or "").split(",") if host.strip()]
    return (explicit or FALLBACK_DOMAINS)[:3]


def build_client(domains=None, cookie=None, update_domain=False):
    options = {"client": {
        "impl": os.environ.get("JM_CLIENT", "api"),
        # 库默认 retry_times=5 在死域名上会拖到几十秒，这里压到 1（同域名再试一次后换域名）。
        "retry_times": env_int("JM_RETRY_TIMES", 1),
        # 4 秒在冷启动 TLS 握手阶段经常直接超时，放宽到可配置。
        # chrome/firefox 的 TLS 指纹在部分网络会被直接重置，safari 指纹实测可用。
        "postman": {"meta_data": {"timeout": env_float("JM_TIMEOUT", 6),
                                  "impersonate": os.environ.get("JM_IMPERSONATE", "safari")}},
    }}
    if domains:
        options["client"]["domain"] = list(domains)
    if cookie:
        from http.cookies import SimpleCookie
        parsed = SimpleCookie()
        parsed.load(cookie)
        options["client"]["postman"]["meta_data"]["cookies"] = {key:item.value for key,item in parsed.items()}
    previous = JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN
    JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN = update_domain
    try:
        value = JmOption.construct(options).new_jm_client()
    finally:
        JmModuleConfig.FLAG_API_CLIENT_AUTO_UPDATE_DOMAIN = previous
    if not cookie and os.environ.get("JM_USERNAME") and os.environ.get("JM_PASSWORD"):
        value.login(os.environ["JM_USERNAME"], os.environ["JM_PASSWORD"])
    return value


def renew_domains():
    """候选域名全挂时，清掉库的"已尝试"标记让它真正去拉新域名（带冷却）。"""
    global _domain_renewed_at
    with _domain_lock:
        if time.monotonic()-_domain_renewed_at < DOMAIN_RENEW_SECONDS:
            return False
        _domain_renewed_at = time.monotonic()
        JmModuleConfig.DOMAIN_API_UPDATED_LIST = None
        return True


def client():
    cookie = request.headers.get("Cookie")
    try:
        return build_client(candidate_domains(), cookie)
    except Exception:
        if os.environ.get("JM_AUTO_DOMAIN", "1") == "0" or not renew_domains():
            raise
        # 域名更新成功后 candidate_domains() 会优先返回新域名。
        return build_client(None, cookie, update_domain=True)


@memoize(600)
def album_data(item_id):
    # 库的 API 适配器把 album.page_count 固定成 0，真实总页数只在 total_photos 里。
    value = client()
    try:
        # 本子不存在时上游返回 data:[]，库解码这个列表会抛 TypeError，属于库自身缺陷。
        data = value.req_api("/album", params={"id": str(item_id)}, require_success=False).res_data
    except TypeError as error:
        if "bytes-like" in str(error):
            raise ApiError(404, "本子不存在") from error
        raise
    if not isinstance(data, dict) or not data.get("name"):
        raise ApiError(404, "本子不存在")
    series = [item for item in (data.get("series") or []) if item.get("id")]
    if series:
        episodes = sorted(((str(item["id"]), int(item.get("sort") or 1), item.get("name") or "")
                           for item in series), key=lambda item: item[1])
        unique = []
        for episode in episodes:
            if not unique or unique[-1][1] != episode[1]:
                unique.append(episode)
        episodes = [list(episode) for episode in unique]
    else:
        # 单章本子自成一章，photo_id 就是 album_id。
        episodes = [[str(item_id), 1, data["name"]]]
    pages = int(data.get("total_photos") or 0)
    remember_pages(item_id, pages)
    return {"id": item_id, "name": data["name"], "pages": pages,
            "views": data.get("total_views"), "tags": data.get("tags") or [], "episodes": episodes}


def photo_token(photo):
    return hashlib.sha256("|".join(str(image.get("filename") or image.get("url") or "") for image in photo["images"]).encode()).hexdigest()[:16]


@memoize(600)
def photo_data(photo_id):
    # fetch_album=False：章节解码只需要图片列表和 scramble_id，省掉一次 album 上游请求。
    try:
        photo = client().get_photo_detail(photo_id, fetch_album=False)
    except TypeError as error:
        if "bytes-like" in str(error):
            raise ApiError(404, "章节不存在") from error
        raise
    return {"name":photo.name,"images":[{"url":image.img_url,"scramble":image.scramble_id,
            "aid":image.aid,"filename":image.img_file_name} for image in photo]}


# 搜索接口不返回页数。看过一次的本子把页数记在进程内，列表页就能直接显示，
# 不额外回源；需要列表里全部都有页数时把 SEARCH_PAGES 设为 1（每页多 10 次上游请求）。
PAGE_HINTS, PAGE_HINT_LIMIT = OrderedDict(), 4096


def remember_pages(comic_id, pages):
    key = str(comic_id)
    PAGE_HINTS[key] = pages
    PAGE_HINTS.move_to_end(key)
    while len(PAGE_HINTS) > PAGE_HINT_LIMIT:
        PAGE_HINTS.popitem(last=False)


def chapter_pages(comic_id):
    """搜索列表的页数：逐本查总页数，失败给 0，不拖垮整个搜索。"""
    try:
        return album_data(int(comic_id))["pages"]
    except Exception:
        return 0


def search_pages(comic_ids):
    counts = {comic_id: PAGE_HINTS.get(str(comic_id), 0) for comic_id in comic_ids}
    pending = [comic_id for comic_id in comic_ids if not counts.get(comic_id)]
    if os.environ.get("SEARCH_PAGES", "0") == "0" or not pending:
        return counts

    def load(comic_id):
        return comic_id, chapter_pages(comic_id)

    if has_request_context():
        load = copy_current_request_context(load)
    deadline = time.monotonic()+env_float("SEARCH_PAGES_TIMEOUT", 6)
    pool = ThreadPoolExecutor(max_workers=min(6, len(pending)))
    try:
        jobs = [pool.submit(load, comic_id) for comic_id in pending]
        for job in as_completed(jobs, timeout=max(0.1, deadline-time.monotonic())):
            try:
                comic_id, pages = job.result()
            except Exception:
                continue
            if pages:
                counts[comic_id] = pages
    except Exception:
        pass  # 超时就返回已统计到的页数，剩下的是 0
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return counts


def decoded_page(photo_id, page):
    info = photo_data(photo_id)
    if not 1 <= page <= len(info["images"]):
        raise ApiError(404,"Page not found")
    item = info["images"][page-1]
    data = download(item["url"], {"User-Agent":"Mozilla/5.0"})
    with Image.open(io.BytesIO(data)) as original:
        if original.width*original.height>int(os.environ.get("MAX_IMAGE_PIXELS","32000000")):
            raise ApiError(413,"原图超过像素预算")
        original.load()
        num = JmImageTool.get_num(item["scramble"],item["aid"],item["filename"])
        if num == 0:
            return original.copy()
        w,h = original.size
        decoded = Image.new("RGB",(w,h))
        over = h%num
        for i in range(num):
            move = math.floor(h/num)
            y_src,y_dst = h-move*(i+1)-over,move*i
            if i == 0:
                move += over
            else:
                y_dst += over
            with original.crop((0,y_src,w,y_src+move)) as stripe:
                decoded.paste(stripe,(0,y_dst))
        return decoded


@app.get("/")
@app.get("/health")
def health():
    return jsonify(status="ok",source="JMComic")


@app.get("/config")
@app.get("/config/")
def config():
    return jsonify({"JMComic":{"name":"JMComic","apiUrl":public_url(),"detailPath":"/album/<id>",
        "photoPath":"/photo/<id>/chapter/<chapter>","searchPath":"/search/<text>/<page>","type":"jmcomic","idType":"numeric","lvgl":True}})


@app.get("/album/<int:item_id>")
@app.get("/album/<int:item_id>/")
def album(item_id):
    info = album_data(item_id)
    return jsonify(item_id=item_id,name=info["name"],page_count=info["pages"],views=info["views"],
        tags=info["tags"],total_chapters=len(info["episodes"]),cover=public_url()+f"/image/cover/{item_id}/cover.jpg")


@app.get("/image/cover/<int:item_id>/<filename>")
def stable_cover(item_id,filename):
    return cover(item_id)


def cover_source(item_id):
    # 域名列表是打乱顺序的，单个域名偶发不可达时不至于整片封面失败。
    domains = list(dict.fromkeys(JmModuleConfig.DOMAIN_IMAGE_LIST or []))[:3]
    if not domains:
        raise ApiError(502,"图片域名未配置")
    fallback = ApiError(404,"封面不存在")
    for domain in domains:
        try:
            body = download(f"https://{domain}/media/albums/{item_id}_3x4.jpg")
        except ApiError as error:
            fallback = error
            if error.status not in (403,404,410,502,503):
                raise
            continue
        if body:
            return body
    raise fallback


@app.get("/album/<int:item_id>/cover")
def cover(item_id):
    # 封面走独立车道：列表页会同时回源十几张封面，不能被页图的并发预算挤成 503。
    return serve(["cover",item_id],lambda:cover_source(item_id),200,ttl=604800,lane="cover")


@memoize(60)
def search_data(value,page):
    upstream_size = JmModuleConfig.PAGE_SIZE_SEARCH
    offset = (page-1)*10
    upstream_page = offset//upstream_size+1
    result = client().search_site(search_query=value,page=upstream_page)
    all_items = [{"comic_id":aid,"title":title,"pages":0} for aid,title in result]
    items = all_items[offset%upstream_size:offset%upstream_size+10]
    counts = search_pages([item["comic_id"] for item in items])
    for item in items:
        item["pages"] = counts.get(item["comic_id"], 0)
    return {"page":page,"has_more":page*10<result.total,"results":items}


@app.get("/search/<value>")
@app.get("/search/<value>/")
@app.get("/search/<value>/<int:page>")
def search(value,page=1):
    if page<1 or not value.strip():
        raise ApiError(400,"无效关键词或页码")
    result = search_data(value,page)
    for item in result["results"]:
        item["cover_url"] = public_url()+f"/image/cover/{item['comic_id']}/cover.jpg"
    return jsonify(result)


@app.get("/photo/<int:item_id>/chapter/<int:chapter>")
def photo_list(item_id,chapter):
    info = album_data(item_id)
    if not 1<=chapter<=len(info["episodes"]):
        raise ApiError(404,"Chapter not found")
    photo_id = info["episodes"][chapter-1][0]
    photo = photo_data(photo_id)
    token = photo_token(photo)
    return jsonify(title=photo["name"],page_count=len(photo["images"]),images=[{"url":public_url()+f"/image/chapter/{photo_id}/{token}/{quote(str(image.get('filename') or f'{page}.jpg'), safe='')}"}
        for page, image in enumerate(photo["images"], 1)])


@app.get("/image/chapter/<int:photo_id>/<content_hash>/<path:page>")
def stable_page(photo_id,content_hash,page):
    photo = photo_data(photo_id)
    if photo_token(photo) != content_hash:
        raise ApiError(404,"图片内容版本已变更，请重新获取章节列表")
    number = 0
    if re.fullmatch(r"[1-9]\d*(?:\.jpg)?",page):
        number = int(page.split(".")[0])
    else:
        for index, image in enumerate(photo["images"], 1):
            if str(image.get("filename") or f"{index}.jpg") == page:
                number = index
                break
    if not 1 <= number <= len(photo["images"]):
        raise ApiError(404,"Page not found")
    return serve(["stable-page",photo_id,content_hash,number],lambda:decoded_page(photo_id,number))


@app.get("/photo/<int:item_id>")
@app.get("/photo/<int:item_id>/")
@app.get("/photo/<int:item_id>/<page>")
def image(item_id,page="0_1.jpg"):
    match = re.fullmatch(r"(?:\d+_)?([1-9]\d*)(?:\.jpg)?",page)
    if not match:
        raise ApiError(400,"无效页码")
    number = int(match[1])
    return serve(["page",item_id,number],lambda:decoded_page(item_id,number))


@app.get("/image/proxy")
def legacy_proxy():
    url = request.args.get("url","")
    # Old lists wrapped our own route. Resolve it locally, without HTTP/encoding twice.
    match = re.fullmatch(r"/photo/(\d+)/(?:\d+_)?([1-9]\d*)\.jpg",urlsplit(url).path)
    if match:
        return image(int(match[1]),match[2])
    if not url:
        raise ApiError(400,"缺少 url")
    return serve(["proxy",url],lambda:download(url))


@app.errorhandler(Exception)
def unexpected(error):
    if isinstance(error,ApiError):
        return jsonify(code=error.status,message=error.message),error.status
    from werkzeug.exceptions import HTTPException
    status = error.code if isinstance(error,HTTPException) else 502
    if not isinstance(error,HTTPException):
        # 上游失败原因要能在 EdgeOne 函数日志里看到，否则只剩一个 502。
        app.logger.exception("JMComic 上游请求失败")
    return jsonify(code=status,message="路由未找到" if status==404 else "JMComic 上游请求或解析失败"),status
