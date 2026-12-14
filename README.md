# PlayZip-Watcher

PlayZip 最新游戏监控：每天检查一次中文站最新游戏列表，发现新上架、原地更新（版本/大小/更新时间变了）或 404 后恢复的游戏，就用 Telegram 机器人发照片消息通知。

- `check_playzip.py`：检查脚本（GitHub Actions 运行）。
- `snapshot.json`：上次检查时每个游戏的样子，下次检查拿来对比。
- `schedule.txt`：推送时间（新加坡时间），在 Telegram 机器人里点“定时”就能改。
- `state.json`：上次检查的时间，用来判断定的那个班次查过没有。
- `.github/workflows/check-playzip.yml`：每天在 6 个候选时间各触发一次，脚本自己判断定的班次查过没有，没查过才真正检查，GitHub 迟到也不会漏；手动运行直接查。

聊天指令（/menu、/schedule、搜游戏）由 Cloudflare Worker 处理，不在这里。
