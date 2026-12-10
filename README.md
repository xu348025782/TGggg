# Telegram 转发搬运

当前版本：`4b0fea4c`（2026-12-10，本地，还没部署）。

## 实现了什么功能

- 把频道帖子转发到收藏夹或 Bot，自动搬到你的频道
- **预览规则（4 张照片，不放视频）**：新帖是预览帖，先取总览里的照片（按原帖顺序），再从评论区拿照片补，一共 4 张，不放视频；一张照片都没有时，预览放 3 个视频；按 md5 去重到 4 张不重复的；没媒体就发第 1 条。总览里没进预览的多余部分，放评论区开头，不会丢
- **小批量**：没有真实评论串、总共不到 10 条时，直接搬成一个帖子，不拆预览+评论
- **相册溢出**：没有真实评论串、10 条以上时，预览帖照常发，评论区放全套（包括预览里那 4 张），评论区的配文清空
- 有评论区的帖子：评论区搬全部内容，多少条都全搬；评论区只搬图片和视频，纯文字评论跳过，媒体下面的配文保留
- 评论区顺序：照片先发、每 10 个一组，照片发完发视频、每 10 个一组，其他文件最后单独成组；每组只带组里第一张带文字的标题；同一次搬运里内容重复的文件（md5）跳过不发，不算失败
- 相邻内容（没有评论串，或者讨论串是空的 0 条回复，内容紧挨着总览后面）：超过 10 条先发预览帖，再把全部搬进评论区；不超过 10 条直接搬成一组，不放评论区
- 相册自动识别（不再问了）：转发相册时等 2 秒收齐——转的是整套就直接搬整套 + 评论区；只转了其中几张，就只搬你转的那几张，不带评论区；发链接也直接搬整套
- 无来源转发（第三方转发不带来源时）：1 个直接搬；多个等 3 秒后让你选，1 正常转发，2 预览+评论（预览同上规则，评论区搬全部，10 条以下也一样）；180 秒不选按正常转发搬
- 不带“转发自”，源删了也不影响已搬好的
- 标题排版和原帖一样：加粗、引用块、隐藏链接、话题、链接都原样搬，图片下面的链接按钮也一起搬（只有网址按钮能搬，回调按钮搬不了）；个别格式发不出去时自动降级发纯文字
- 同一套相册 5 分钟内只搬一次，后面再转直接跳过（按搬完的时间算）；但只转其中几张时不按整套去重，不同的几张 5 分钟内也能接着搬
- 搬运中可以取消：发 `/cancel` 或 `/取消`，正在搬的停下来，排队的也清了；已经发出去的不会撤回，已经下载到服务器的文件会删掉。扫完提示（段2）上还有“❌ 取消这个搬运”按钮，只停这一条，排队的不动
- 下载失败就地重试 5 次（每次隔 3 秒），还不行就记一条失败继续搬，不会把整条搬运弄断；下载时文件引用过期了会自动重新取一次再下
- 批量发送失败就单张补发，坏文件跳过记失败，不会把整组弄断（评论区、直接批量、追加都一样）
- 4 线程并行下载和上传：5MB 以上的文件用 4 个连接同时传，小文件走单连接；下载 20MB 约 5MB/s，上传 20MB 约 2.6MB/s（单线程只有 0.4MB/s）
- 视频封面：发视频时自动用 ffmpeg 截第 1 秒那帧当封面（320 以内、小于 200KB），并补真实时长/宽高，支持边下边播；下载的文件名会按来源类型加扩展名（.mp4/.jpg 等），视频不会再被认成普通文件
- 单文件上限 10G，一批上限 10G，尽量 10 张一组搬；一批超过 10G 就一张张发
- 流量限制：双向算，每台服务器单独算（不是几台共用一个池子）；大脑 6T、每月 7 号清零，wakaka 4T、每月 21 号清零；限额以自己的 settings.json 为准
- 每天早上 8 点自动推昨日流量统计（搬运流量 + 服务器总流量各一行），也能随时查当日 / 本账期用了多少；多台服务器时每台各推各的
- 搬完的回复一行一个情况，写搬到哪个频道和新帖编号
- Bot 菜单（`/start`）：先是 📈 进度，再是 [搬运设置] / [同步设置] 两个子菜单，下面是 📊 流量相关 / ⚙️ 设置、❓ 帮助 / ❌ 取消搬运。点搬运设置进去才是绑定的频道（每行两个，点一下切换目标频道），下面是 ➕ 绑定新频道 / 🗑️ 删除绑定；点同步设置进去是同步源频道（每行两个，和搬运设置一个格式，数量不限），下面是 ➕ 添加源频道 / 🗑️ 删除同步频道。绑完频道或加完同步源后会自动跳回对应的设置菜单，不用再点 `/start`。Bot 启动时会自动注册命令，点输入框旁边的 ☰ 菜单按钮就能看到命令列表，顺序是：/start、/progress、/dest、/set_dest、/today、/traffic、/cancel、/help
- 同步设置：加一个源频道后，对方有新帖子就自动搬。只搬加上之后的新帖子，不补历史；等 5 分钟没新帖子才算一波发完了，再隔 12 小时搬（对方 3 点发的，15 点才搬到你这边）；每 10 分钟补扫一次，漏掉的捞回来。补扫和新帖不会把已经收进缓冲或排进待搬队列的帖子重复排进去（重启后这个记号会丢，补扫会把没搬完的找回来，不会漏）。搬运格式和手动搬一样（预览+评论规则照旧），不是原样镜像；同一批里漏掉的补搬会追加到原来那个帖子的评论区，漏掉的单独一帖只能当新帖子发，排在后面。每个同步源有自己的目标频道：加上时默认用当前目标，同步设置里点一个源能看到它同步到哪，点 🔄 改目标频道可以重选（从已绑的频道里挑）；改了之后还没到时间的批次跟着去新的频道，已经搬完的不动；手动搬运和追加还是用当前目标，不受影响
- 查进度：发 `/进度` 或点菜单里的 📈 进度，正在搬就回搬到第几组、多少条，没在搬就回“现在没有在搬的”
- 一台服务器绑一个 Bot：每台跑自己的 copy_listener.py + 自己的 Bot，人工看哪台空闲就转给哪台的 Bot，两台能同时搬；一个频道只能绑一个讨论组，但不同帖子搬到同一频道时各有各的评论串，互不干扰

## 追加到评论区（append）

- 发自己频道帖子的链接，就进追加模式（5 分钟内有效）：再发要追加的文件或外面频道的链接，发完点「✅ 发完了，开始追加」立刻开始，不点就等 60 秒没新文件自动开始；一批搬完后追加模式还留着（不会因为缓冲空了就退出），晚到的文件还能接着收，直到 5 分钟超时或取消
- 追加模式里发 Bot/私聊消息的链接：`tg://openmessage?user_id=...&message_id=...`，取那条消息的媒体进追加缓冲；发首尾两个这种链接（一条消息里发两个），按号段取中间这一段的全部媒体，一次性加入追加，两个链接必须是同一个对话；单条链接分开发（10 秒内发第二条）也能凑成号段
- 两个 `/start` 之间的一批自动识别（追加和正常搬运都能用）：发 Bot 对话里任意一条的链接（那个 `/start` 本身、或这批里的任意一个内容），工具会往前找最近的一个 `/start`、往后找下一个 `/start`，把中间 Bot 发的全部媒体当一整批；追加模式里进追加缓冲，正常搬运模式里当一次搬运直接搬（>=10 个走预览+评论，<10 个直接一组）；最新的一批（后面还没有第二个 `/start`）就取最后一个 `/start` 之后的所有内容；找不到 `/start` 边界时按老办法只取单条
- 追加正在跑的时候，后到的文件继续排队，不会被 5 分钟超时打断；晚到的消息也不会取消正在跑的追加
- 追加目标必须是相册的**第 1 张图**的链接（数字最小的那张）：讨论串只挂在第 1 张图上，用中间或最后一张图的链接会报“消息 ID 无效”，因为那张图没有讨论串
- 发链接和转发都能追加：发外面频道的链接，服务器按链接把帖子取下来；转发文件，直接把转发的收进追加缓冲；两种都会顺带取源帖的评论串一起追加（发链接、转发都一样）
- 去重靠 Telegram 文件指纹（photo/document id），不用下载评论区内容就能比对；追加前先比对，比对完会提示“比对完了 / 新加：X 个，跳过重复：Y 个 / 开始下载…”，已经在目标帖里的跳过不下，只下新的
- 追加进度也能查：追加在跑的时候发 `/进度`，回“正在追加：帖子 X / 已下载 X/Y 个，已发送 Z/Y 个，跳过重复 W 个”；正常搬运还是回“正在搬”
- 追加时又来了新文件，做完这批再追加下一批；一批搬完后追加模式还留着，不会因为缓冲空了就退出，晚到的文件还能接着收，直到 5 分钟超时或取消才退出
- 追加中的帖子发 `/cancel` 也能停；追加模式超时（5 分钟没发文件）自动退出
- 注意：重新上传的转发（第三方把来源去掉了）没有来源信息，取不到它的评论串，只能追加转发的这几个文件；想带评论串就发原帖链接
- 追加状态只在内存里，服务器重启就没了，重启后要重新发目标帖链接进追加模式

## 怎么在 VPS 上部署

只写 Debian / Ubuntu，不考虑 Alpine。

1. 在 https://my.telegram.org 申请 api_id / api_hash

2. 目标频道提前绑好讨论组

3. 装 git 和 Python（这 2 个必须先装，不然下面会报错），还有 ffmpeg（视频封面要用）：

```
apt update && apt install -y git python3 python3-venv python3-pip curl ffmpeg
apt install -y python3.11-venv
```

如果第 5 步建 venv 时提示 `ensurepip is not available`，就先跑 `apt install -y python3.11-venv`，再删掉重建：`rm -rf venv` 后重新跑第 5 步。

4. 从 GitHub 拉代码：

```
mkdir -p ~/copy-thread && cd ~/copy-thread
git clone https://github.com/xu348025782/TGggg.git .
```

5. 装依赖（cryptg 是 C 写的加解密，4 线程传大文件时 CPU 占用低很多，一定要装）：

```
python3 -m venv venv
source venv/bin/activate
pip install telethon cryptg qrcode pillow
```

6. 扫码登录监听号（不要用手机号+验证码，验证码经常收不到）：

```
export TG_API_ID=你的api_id
export TG_API_HASH=你的api_hash
bash qr.sh
```

终端会打印一个二维码，马上用手机 Telegram 扫（设置 → 设备 → 关联桌面设备），码 30-60 秒就过期，扫慢了重新跑一遍；开了两步验证的，扫完码还要输一次验证密码。登上后会显示你的号 ID。

扫码登录用的是仓库里的两个文件，一定要传到 git（里面没有密钥，放心传）：
- `qr.sh`：入口，读 start.sh 里的 api_id / api_hash，再调下面的 Python 脚本
- `qr_login_ascii.py`：真正扫码登录的脚本，在终端打印二维码、等扫码、处理两步验证

这两个文件只在两种时候用：第一次在新服务器上登录监听号时，以及 `copy_listener.session` 丢了、过期、被顶掉需要重新登录时。平时跑着不用管它们。

7. 再把 Bot Token 写进启动脚本，以后就不用每次输 api 和 Token 了：

```
cat > start.sh << 'EOF'
#!/bin/bash
cd ~/copy-thread
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo 没装 ffmpeg，正在自动安装（视频封面要用）……
  (apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ffmpeg) || echo ffmpeg 自动安装失败，视频将没有封面，不影响搬运
fi
source venv/bin/activate
export TG_API_ID=你的api_id
export TG_API_HASH=你的api_hash
export TG_BOT_TOKEN=你的Bot Token
nohup python3 copy_listener.py --self-mode > listener.log 2>&1 &
for i in $(seq 1 15); do
  sleep 1
  if grep -q "监听号已登录" listener.log && grep -q "Bot 已登录" listener.log; then
    echo "启动成功：监听号和 Bot 都登录了"
    exit 0
  fi
done
echo "登录超时，没看到登录成功，看日志：tail -n 20 listener.log"
EOF
chmod 700 start.sh
echo "start.sh" >> .gitignore
```

8. 用 systemd 跑（开机自启，挂了 10 秒后自动重启；不要再用 `./start.sh` 手动起，手动起的和 systemd 管的会打架）：

```
cat > /etc/systemd/system/copy-listener.service << 'EOF'
[Unit]
Description=Telegram comment-thread copy listener
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/copy-thread
Environment=TG_API_ID=你的api_id
Environment=TG_API_HASH=你的api_hash
Environment=TG_BOT_TOKEN=你的Bot Token
ExecStart=/root/copy-thread/venv/bin/python copy_listener.py --self-mode
Restart=always
RestartSec=10
StandardOutput=append:/root/copy-thread/listener.log
StandardError=append:/root/copy-thread/listener.log

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable copy-listener
systemctl start copy-listener
sleep 5
systemctl status copy-listener --no-pager | head -3
tail -n 20 listener.log
```

看到“监听号已登录”和“Bot 已登录”才算起来。以后重启、停、看状态都用 `systemctl restart/stop/status copy-listener`。

## 多台服务器怎么跑（一台绑一个 Bot）

每台都是独立的大脑，各跑各的 copy_listener.py + 各绑各的 Bot，人工看哪台空闲就转给哪台的 Bot，两台能同时搬。

1. 每台按上面部署的第 3、4、5 步装好，再按第 6 步扫码登录监听号（每台都要单独扫一次码，不能把一台的 `*.session` 文件拷到另一台，会把登录顶掉）
2. 每台在 BotFather 建一个自己的 Bot，拿到 Token，写进那台 systemd 服务的 `Environment=TG_BOT_TOKEN` 行（和 start.sh 里那份保持一致）
3. 每台在自己的 Bot 里发 `/set_dest @目标频道` 设目标频道（可以设成同一个频道，也可以各设不同的）
4. 每台的流量限额单独算：比如大脑 6T、附属机 4T，在那台的 Bot 里发 `/set_traffic_limit 4000` 就行（限额存在那台的 settings.json 里，重启也不丢）
5. 每天 8 点的日报每台各推各的，只推自己的流量

## 换服务器怎么跑

1. 旧服务器上先停掉：先确认没有正在搬的任务，再 `systemctl stop copy-listener`（不要用 `pkill -f copy_listener.py`，会把 SSH 自己也杀掉）
2. 保存这 6 个文件，拷到新服务器的 `~/copy-thread/` 里：
   - `copy_listener.session`（用户号登录，不用再扫码）
   - `bot_listener.session`（Bot 登录）
   - `dest_channel.txt`（当前目标频道）
   - `traffic.json`（本月流量用了多少）
   - `settings.json`（绑定的频道 + 流量限额这些设置）
   - `start.sh`（里面有 api_id、api_hash、Bot Token，不用再找）
3. 新服务器上按上面部署的第 3、4、5 步装好 git、Python、venv、telethon 和 ffmpeg，`git clone` 你的仓库
4. 把上面 6 个文件放进 `~/copy-thread/`，按上面第 8 步装好 systemd 服务再 `systemctl start copy-listener` 就行，不用再扫码、不用再找 api

## 怎么使用

- 把喜欢的频道帖子转发到自己的“收藏夹”就行，不用发链接，关掉手机它也在 VPS 上自己跑，搬完在收藏夹里回你
- 转发受限、发不了的帖子：发帖子链接给收藏夹或 Bot，一样搬；链接直接搬整套（相册或 #话题 整套），不用一张张转
- 第三方转发到收藏夹不带来源时，改用 Bot 触发：先在 BotFather 建个 Bot 拿到 Token，启动时加 `--bot-token 你的Token`，再把帖子转发给这个 Bot 就开始搬，Bot 里也能发命令
- 设目标频道：在收藏夹或 Bot 里发 `/set_dest @你的频道`
- 换频道：在收藏夹或 Bot 里发 `/start`，点绑定的频道就能切；没绑过的先发 `/bind @新频道` 绑上，最多绑 8 个，点“删除绑定”能删
- 查流量：在收藏夹或 Bot 里发 `/traffic` 查本账期用了多少、还剩多少，发 `/today` 查当日用了多少
- 改流量限额：在收藏夹或 Bot 里发 `/set_traffic_limit 4000`，就改成每月 4T
- 查进度：在收藏夹或 Bot 里发 `/进度`，或点菜单里的 📈 进度；追加在跑时也显示追加进度
- 改清零日：在收藏夹或 Bot 里发 `/set_traffic_day 15`，就改成每月 15 号清零
- 取消搬运：在收藏夹或 Bot 里发 `/cancel` 或 `/取消`，或点扫完提示上的“❌ 取消这个搬运”
- 追加到评论区：发自己频道帖子的链接（相册要发第 1 张图的链接）进追加模式，再发要追加的文件或外面频道的链接，发完点“发完了”立刻开始，不点就等 60 秒没新文件自动开始
- 看帮助：在收藏夹或 Bot 里发 `/help`
- 查日志：`tail -f listener.log`
- 开机自启：已经装了 systemd 服务 `copy-listener`，服务器重启后自动起来，进程挂了也会自动重启（10 秒后）。平时用 `systemctl status copy-listener` 看状态、`systemctl restart copy-listener` 重启、`systemctl stop copy-listener` 停掉；不要再用 `kill 进程号` + `./start.sh` 那套手动的了，手动起的和 systemd 管的会打架
- 以后更新：等搬完再更新。**不要 `git pull`**，服务器上的代码比 GitHub 新，`git pull` 会把旧版本盖回来。正确做法是把新版 `copy_listener.py` 传到服务器，校验、重启：

```
# 先确认两台都没在搬（没有 /tmp/copy_listener_* 临时目录在动、日志没新进度）
scp -P 端口 copy_listener.py root@服务器:~/copy-thread/copy_listener.py
ssh -p 端口 root@服务器 "cd ~/copy-thread && ./venv/bin/python -m py_compile copy_listener.py && md5sum copy_listener.py && systemctl restart copy-listener && sleep 5 && systemctl status copy-listener --no-pager | head -3"
```

重启后看日志里有“监听号已登录”和“Bot 已登录”才算起来。改完先把文件发给用户留一份，再部署，不要直接在服务器上改完就不管。

## 注意事项

- 目标频道要提前绑好讨论组，不然新帖没有评论区；需要放评论区的搬运会在发预览帖之前先检查，没绑就直接报错，不会留下一个没评论区的预览帖
- 你的号必须是目标频道管理员，且能在目标讨论组里发言
- 你的号要能看到源频道、能进源讨论组
- 不要把 `*.session`、`dest_channel.txt`、`traffic.json`、`settings.json`、`start.sh` 传到 GitHub，里面有登录凭证和你的频道、流量记录
- 用主号跑量大了容易被限流，先拿一两条测试
- 换服务器时先停掉旧的，别两台同时跑同一个 Bot，再把上面 6 个文件拷到新服务器；多台同时跑时每台必须用自己的 Bot，不能共用一个 Token
- 正在搬的时候别更新、别重启，等 Bot 回“搬完了”再动，不然正在搬的那条会断掉（队列只在内存里，重启就丢了）；追加模式也一样，重启就退出追加模式
- 预览那几张图会传两遍（新帖一次、评论区一次），流量也算两遍
- 别删预览帖的第 1 张图（带标题的那张）：评论区是挂在讨论组里第 1 张图的转发下面的，删第 1 张会把整条评论串一起删掉，找不回来；删第 2 张往后的图没事
- 追加目标也要用第 1 张图的链接，不然工具找不到讨论串，追加会失败
- 千万别把一台的 `*.session` 文件拷到另一台，会把登录顶掉（AuthKeyDuplicatedError），两台都登不上；每台都要自己扫码登录
- 磁盘空间不够时（剩余不到 500M），搬运会在下载前停掉，已搬好的留着，没搬的加不进去；文件是按批发的，发完一批就删一批，空间会腾出来
