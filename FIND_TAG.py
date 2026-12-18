import csv
import requests

HEADERS = {"User-Agent": "Mozilla/5.0"}

# 1. 抓取繁體中文與英文官方標籤清單
zh_resp = requests.get("https://store.steampowered.com/tagdata/populartags/tchinese", headers=HEADERS, timeout=15)
en_resp = requests.get("https://store.steampowered.com/tagdata/populartags/english", headers=HEADERS, timeout=15)
zh_resp.raise_for_status()
en_resp.raise_for_status()

zh_map = {int(item["tagid"]): item["name"].strip() for item in zh_resp.json()}
en_map = {int(item["tagid"]): item["name"].strip() for item in en_resp.json()}

# 2. 取繁中與英文 tag_id 的聯集並排序（避免漏掉剛新增、尚未翻譯的標籤）
all_ids = sorted(set(zh_map) | set(en_map))
merged = [
    {
        "tag_id": tid,
        "name_zh": zh_map.get(tid) or en_map.get(tid, ""),
        "name_en": en_map.get(tid, ""),
    }
    for tid in all_ids
]

# 3. 匯出成 CSV（utf-8-sig 可避免 Excel 開啟中文亂碼）
with open("game_data/steam_tags.csv", "w", newline="", encoding="utf-8-sig") as f:
    writer = csv.DictWriter(f, fieldnames=["tag_id", "name_zh", "name_en"])
    writer.writeheader()
    writer.writerows(merged)

print(f"完成！共匯出 {len(merged)} 筆標籤至 steam_tags.csv")