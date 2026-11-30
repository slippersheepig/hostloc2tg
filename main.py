import asyncio
import logging
import os
import random
import time
import uuid
from collections import OrderedDict
from urllib.parse import urljoin, urlparse

import telegram
from bs4 import BeautifulSoup
from curl_cffi import requests as requests_cffi
from dotenv import dotenv_values

# 日志配置：带时间戳与级别，便于在容器日志中排查问题
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# 从 .env 文件中读取配置
config = dotenv_values("/opt/h2tg/.env")

# 必需配置项缺失时直接退出并给出明确提示
missing_keys = [key for key in ("BOT_TOKEN", "CHANNEL_ID") if not config.get(key)]
if missing_keys:
    raise SystemExit(f"缺少必需的配置项: {', '.join(missing_keys)}，请检查 .env 文件")

# Telegram Bot 的 API Token
BOT_TOKEN = config["BOT_TOKEN"]
# Telegram Channel 的 ID
CHANNEL_ID = config["CHANNEL_ID"]
# 关键字白名单（英文逗号分隔，为空则推送全部新帖）
whitelist_config = config.get("KEYWORDS_WHITELIST")
KEYWORDS_WHITELIST = whitelist_config.split(",") if whitelist_config else []
# 关键字黑名单（命中任一关键字则不推送）
blacklist_config = config.get("KEYWORDS_BLACKLIST")
KEYWORDS_BLACKLIST = blacklist_config.split(",") if blacklist_config else []
# 忽略的图床域名
ignored_domains_config = config.get("IGNORED_DOMAINS")
IGNORED_DOMAINS = ignored_domains_config.split(",") if ignored_domains_config else []

# 创建 Telegram Bot 实例
bot = telegram.Bot(token=BOT_TOKEN)

# 上次检查的时间戳，初始设为当前时间 - 3 分钟
last_check = int(time.time()) - 180
# 保存已推送过的新帖链接（按插入顺序保留最近 MAX_PUSHED_POSTS 条，避免长期运行内存缓慢增长）
pushed_posts = OrderedDict()

# Telegram 单条消息上限为 4096 字符，预留标题、链接与附件的开销
MAX_CONTENT_LENGTH = 3500
# 网页/图片请求的超时时间（秒），避免请求挂起阻塞整个轮询
REQUEST_TIMEOUT = 30
# 已推送链接的保留数量上限
MAX_PUSHED_POSTS = 1000

# 模拟浏览器的请求头（Host 由请求库按实际 URL 自动设置，不写死）
headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Accept-Encoding": "gzip, deflate, br",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "DNT": "1",
    "Pragma": "no-cache",
    "Priority": "u=0, i",
    "Sec-Ch-Ua": '"Chromium";v="131", "Microsoft Edge";v="131", "Not?A_Brand";v="99"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


# 转义 Telegram 旧版 Markdown 的特殊字符，避免消息解析失败
def escape_markdown(text):
    for char in ("*", "_", "`", "["):
        text = text.replace(char, f"\\{char}")
    return text


# 下载图片并返回文件路径
def download_image(photo_url):
    try:
        # 检查图片链接的域名是否在忽略列表中（支持模糊匹配）
        domain = urlparse(photo_url).netloc
        if any(ignored_domain in domain for ignored_domain in IGNORED_DOMAINS):
            logger.info("忽略图床域名: %s", domain)
            return None

        response = requests_cffi.get(photo_url, headers=headers, impersonate="chrome124", timeout=REQUEST_TIMEOUT)
        if response.status_code == 200:
            file_path = f"temp_{uuid.uuid4().hex}.jpg"
            with open(file_path, "wb") as f:
                f.write(response.content)
            return file_path
        return None
    except Exception as e:
        logger.error("下载图片时发生错误: %s", e)
        return None


# 发送消息到 Telegram Channel
async def send_message(msg, photo_urls=None, attachment_urls=None):
    photo_urls = photo_urls or []
    attachment_urls = attachment_urls or []
    media = []

    # 下载图片并加入媒体列表（Telegram 媒体组最多 10 张）
    for photo_url in photo_urls[:10]:
        file_path = download_image(photo_url)
        if file_path:
            with open(file_path, "rb") as f:
                media.append(telegram.InputMediaPhoto(media=f))
            os.remove(file_path)
        else:
            # 下载失败时使用原始 URL 作为备份
            media.append(telegram.InputMediaPhoto(media=photo_url))

    # 发送图片：媒体组要求 2-10 张，单张图片改用 send_photo
    if len(media) == 1:
        await bot.send_photo(chat_id=CHANNEL_ID, photo=media[0].media)
    elif media:
        await bot.send_media_group(chat_id=CHANNEL_ID, media=media)

    # 发送文本消息和附件
    message = msg
    if attachment_urls:
        message += "\n附件链接：\n" + "\n".join(attachment_urls)

    await bot.send_message(chat_id=CHANNEL_ID, text=message, parse_mode="Markdown")


# 解析帖子内容
def parse_post_content(post_link):
    try:
        response = requests_cffi.get(post_link, headers=headers, impersonate="chrome124", timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        html_content = response.text

        soup = BeautifulSoup(html_content, "html.parser")
        post_content_tag = soup.find("td", {"class": "t_f", "id": lambda x: x and x.startswith("postmessage_")})

        content = ""
        photo_urls = []
        attachment_urls = []

        if post_content_tag:
            content = post_content_tag.get_text("\n", strip=True)
            # 提取所有图片链接（跳过表情图片）
            photo_tags = post_content_tag.find_all("img")
            photo_urls = [
                tag["src"] if tag["src"].startswith("http") else urljoin(post_link, tag["src"])
                for tag in photo_tags
                if "src" in tag.attrs and "smiley" not in tag["src"]
            ]

            # 提取所有附件链接
            attachment_tags = post_content_tag.select("a[href*='forum.php?mod=attachment']")
            attachment_urls = [urljoin(post_link, tag["href"]) for tag in attachment_tags]

        return content, photo_urls, attachment_urls

    except Exception as e:
        logger.error("解析帖子内容时发生错误: %s", e)
        return "", [], []


# 解析相对时间文本为时间戳，无法识别时返回 None
def parse_relative_time(relative_time_str):
    try:
        parts = relative_time_str.split()
        value = int(parts[0])
    except (ValueError, IndexError):
        return None
    if "秒" in relative_time_str:
        return int(time.time()) - value
    if "分钟" in relative_time_str:
        return int(time.time()) - value * 60
    if "小时" in relative_time_str:
        return int(time.time()) - value * 3600
    return None


# 检查 hostloc.com 的新帖子
async def check_hostloc():
    global last_check
    try:
        # 发送请求，获取最新的帖子链接和标题
        response = requests_cffi.get(
            "https://www.hostloc.com/forum.php?mod=guide&view=newthread",
            headers=headers,
            impersonate="chrome124",
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        html_content = response.text

        # 解析 HTML 内容，提取最新的帖子链接和标题
        soup = BeautifulSoup(html_content, "html.parser")
        post_links = soup.select(".xst")

        post_time = None
        # 帖子列表按新到旧排序，倒序处理即按发布时间先后推送
        for link in reversed(post_links):
            post_link = "https://www.hostloc.com/" + link["href"]
            # 标题可能包含内联格式，get_text 比 string 更稳妥
            post_title = link.get_text()

            # 获取帖子发布时间
            em_tag = link.parent.find_next("em") if link.parent else None
            post_time = parse_relative_time(em_tag.text if em_tag else "")

            # 若帖子未推送过、发布时间在上次检查时间之后，且通过关键字过滤，则推送到 Telegram Channel
            if post_link not in pushed_posts and post_time is not None and post_time > last_check:
                if (not KEYWORDS_WHITELIST or any(keyword in post_title for keyword in KEYWORDS_WHITELIST)) and not any(keyword in post_title for keyword in KEYWORDS_BLACKLIST):
                    pushed_posts[post_link] = None
                    # 超出上限时移除最早加入的链接记录
                    if len(pushed_posts) > MAX_PUSHED_POSTS:
                        pushed_posts.popitem(last=False)

                    # 解析帖子内容（含文字、多张图片和附件）
                    post_content, photo_urls, attachment_urls = parse_post_content(post_link)

                    # 构建消息文本：标题加粗，正文超长时截断
                    title = escape_markdown(post_title)
                    content = escape_markdown(post_content)
                    if len(content) > MAX_CONTENT_LENGTH:
                        content = content[:MAX_CONTENT_LENGTH] + "\n...(内容过长，已截断)"
                    message = f"*{title}*\n{post_link}\n{content}"

                    # 单条帖子发送失败只记录错误，不影响后续帖子推送
                    try:
                        await send_message(message, photo_urls, attachment_urls)
                    except Exception as e:
                        logger.error("发送消息失败: %s\n%s", post_link, e)

        # 更新上次检查时间为最新帖子的发布时间
        if post_links and post_time is not None:
            last_check = post_time

    except Exception as e:
        logger.error("检查新帖时发生错误: %s", e)


# 定时执行检查任务
async def run_scheduler():
    while True:
        try:
            await check_hostloc()
        except Exception as e:
            logger.error("调度错误: %s", e)
        await asyncio.sleep(random.uniform(60, 120))


if __name__ == "__main__":
    asyncio.run(run_scheduler())
