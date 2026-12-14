"""手动发布一篇成稿：python publish_manual.py manual/xxx.json —— 写入站点并推送 Telegram 全文（超长自动分条）。"""
import json, sys, time, html
import site_builder
from main import send_telegram, split_telegram

post = json.load(open(sys.argv[1], encoding="utf-8"))
site_builder.publish(post)
body = post["html"]
if post.get("title") and post["title"] not in body[:300]:
    body = f"<b>{html.escape(post['title'])}</b>\n\n{body}"
chunks = split_telegram(body)
for i, c in enumerate(chunks):
    if i:
        time.sleep(1.5)
    send_telegram(c)
print(f"published {post.get('slug')} in {len(chunks)} telegram message(s)")
