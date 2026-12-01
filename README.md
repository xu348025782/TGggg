# Telegram 转发搬运


## 实现了什么功能

- 把频道帖子转发到收藏夹或 Bot，自动搬到你的频道
- 有评论区的帖子：新帖是预览帖，按原帖顺序取总览的媒体（图和视频都留着，不专门去掉视频），不足 5 个再从评论区拿照片补（不拿视频），总共最多 5 个；评论区里搬全部内容，多少条都全搬；总览里没进预览的多余部分，放评论区开头，不会丢
- 没评论区的帖子：也搬，单视频、多图相册都行
- 相邻内容（没有评论串，内容紧挨着总览后面）：超过 10 条先发预览帖（同上规则，最多 5 个），再把全部搬进评论区；不超过 10 条直接搬成一组，不放评论区
- 相册选择：转发相册里的一张时，先问搬整套还是只搬勾选的（两个按钮：搬整套 / 搬勾选的），30 秒不点默认搬整套；搬勾选的只搬你转发的这一个视频，不带评论区
- 无来源转发（第三方转发不带来源时）：1 个直接搬；多个等 3 秒后让你选，1 正常转发，2 预览+评论（预览同上规则，评论区搬全部，10 条以下也一样）；180 秒不选按正常转发搬
- 不带“转发自”，源删了也不影响已搬好的
- 标题排版和原帖一样：加粗、引用块、隐藏链接、话题、链接都原样搬，图片下面的链接按钮也一起搬（只有网址按钮能搬，回调按钮搬不了）；个别格式发不出去时自动降级发纯文字
- 评论区只搬图片和视频，纯文字评论跳过，媒体下面的配文保留
- 同一套相册 5 分钟内只搬一次，后面再转直接跳过
- 搬运中可以取消：发 `/cancel` 或 `/取消`，正在搬的停下来，排队的也清了；已经发出去的不会撤回，已经下载到服务器的文件会删掉。扫完提示（段2）上还有“❌ 取消这个搬运”按钮，只停这一条，排队的不动
- 4 线程并行下载和上传：5MB 以上的文件用 4 个连接同时传，小文件走单连接；下载 20MB 约 5MB/s，上传 20MB 约 2.6MB/s（单线程只有 0.4MB/s）
- 视频封面：发视频时自动用 ffmpeg 截第 1 秒那帧当封面（320 以内、小于 200KB），并补真实时长/宽高，支持边下边播
- 单文件上限 10G，一批上限 10G，尽量 10 张一组搬
- 流量限制：双向算，每台服务器单独算（不是几台共用一个池子），默认每月 6T，每月 1 号清零，可改成每月几号清零；每台的限额以自己的 settings.json 为准
- 每天早上 8 点自动推昨日流量统计（搬运流量 + 服务器总流量各一行），也能随时查当日 / 本账期用了多少；多台服务器时每台各推各的
- 搬完的回复一行一个情况，写搬到哪个频道和新帖编号
- Bot 菜单（`/start`）：绑定的频道每行两个，点一下就切换目标频道，切换后回频道名不回数字 ID；下面是 ➕ 绑定新频道 / 🗑️ 删除绑定、📊 流量相关 / ⚙️ 设置两个子菜单、❓ 帮助 / ❌ 取消搬运，还有单独一行的 📈 进度
- 查进度：发 `/进度` 或点菜单里的 📈 进度，正在搬就回搬到第几组、多少条，没在搬就回“现在没有在搬的”
- 一台服务器绑一个 Bot：每台跑自己的 copy_listener.py + 自己的 Bot，人工看哪台空闲就转给哪台的 Bot，三台能同时搬；一个频道只能绑一个讨论组，但不同帖子搬到同一频道时各有各的评论串，互不干扰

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

8. 放后台跑：

```
./start.sh
tail -n 20 listener.log
```

## 多台服务器怎么跑（一台绑一个 Bot）

每台都是独立的大脑，各跑各的 copy_listener.py + 各绑各的 Bot，人工看哪台空闲就转给哪台的 Bot，三台能同时搬。

1. 每台按上面部署的第 3、4、5 步装好，再按第 6 步扫码登录监听号（每台都要单独扫一次码，不能把一台的 `*.session` 文件拷到另一台，会把登录顶掉）
2. 每台在 BotFather 建一个自己的 Bot，拿到 Token 写进那台的 start.sh
3. 每台在自己的 Bot 里发 `/set_dest @目标频道` 设目标频道（可以设成同一个频道，也可以各设不同的）
4. 每台的流量限额单独算：比如大脑 6T、附属机 4T，在那台的 Bot 里发 `/set_traffic_limit 4000` 就行（限额存在那台的 settings.json 里，重启也不丢）
5. 每天 8 点的日报每台各推各的，只推自己的流量

## 换服务器怎么跑

1. 旧服务器上先停掉：先确认没有正在搬的任务，再 `kill 旧进程号`（不要用 `pkill -f copy_listener.py`，会把 SSH 自己也杀掉）
2. 保存这 6 个文件，拷到新服务器的 `~/copy-thread/` 里：
   - `copy_listener.session`（用户号登录，不用再扫码）
   - `bot_listener.session`（Bot 登录）
   - `dest_channel.txt`（当前目标频道）
   - `traffic.json`（本月流量用了多少）
   - `settings.json`（绑定的频道 + 流量限额这些设置）
   - `start.sh`（里面有 api_id、api_hash、Bot Token，不用再找）
3. 新服务器上按上面部署的第 3、4、5 步装好 git、Python、venv、telethon 和 ffmpeg，`git clone` 你的仓库
4. 把上面 6 个文件放进 `~/copy-thread/`，跑 `./start.sh` 就行，不用再扫码、不用再找 api

## 怎么使用

- 把喜欢的频道帖子转发到自己的“收藏夹”就行，不用发链接，关掉手机它也在 VPS 上自己跑，搬完在收藏夹里回你
- 转发受限、发不了的帖子：发帖子链接给收藏夹或 Bot，一样搬
- 第三方转发到收藏夹不带来源时，改用 Bot 触发：先在 BotFather 建个 Bot 拿到 Token，启动时加 `--bot-token 你的Token`，再把帖子转发给这个 Bot 就开始搬，Bot 里也能发命令
- 设目标频道：在收藏夹或 Bot 里发 `/set_dest @你的频道`
- 换频道：在收藏夹或 Bot 里发 `/start`，点绑定的频道就能切；没绑过的先发 `/bind @新频道` 绑上，最多绑 8 个，点“删除绑定”能删
- 查流量：在收藏夹或 Bot 里发 `/traffic` 查本账期用了多少、还剩多少，发 `/today` 查当日用了多少
- 改流量限额：在收藏夹或 Bot 里发 `/set_traffic_limit 4000`，就改成每月 4T
- 查进度：在收藏夹或 Bot 里发 `/进度`，或点菜单里的 📈 进度
- 改清零日：在收藏夹或 Bot 里发 `/set_traffic_day 15`，就改成每月 15 号清零
- 取消搬运：在收藏夹或 Bot 里发 `/cancel` 或 `/取消`，或点扫完提示上的“❌ 取消这个搬运”
- 看帮助：在收藏夹或 Bot 里发 `/help`
- 查日志：`tail -f listener.log`
- 以后更新：等搬完再更新，跑下面这串命令（先停掉旧的，再拉新代码，再启动）：

```
cd ~/copy-thread
kill 旧进程号; sleep 2; git pull; ./start.sh
```

## 注意事项

- 目标频道要提前绑好讨论组，不然新帖没有评论区；需要放评论区的搬运会在发预览帖之前先检查，没绑就直接报错，不会留下一个没评论区的预览帖
- 你的号必须是目标频道管理员，且能在目标讨论组里发言
- 你的号要能看到源频道、能进源讨论组
- 不要把 `*.session`、`dest_channel.txt`、`traffic.json`、`settings.json`、`start.sh` 传到 GitHub，里面有登录凭证和你的频道、流量记录
- 用主号跑量大了容易被限流，先拿一两条测试
- 换服务器时先停掉旧的，别两台同时跑同一个 Bot，再把上面 6 个文件拷到新服务器；多台同时跑时每台必须用自己的 Bot，不能共用一个 Token
- 正在搬的时候别更新、别重启，等 Bot 回“搬完了”再动，不然正在搬的那条会断掉（队列只在内存里，重启就丢了）
- 预览那几张图会传两遍（新帖一次、评论区一次），流量也算两遍
- 别删预览帖的第 1 张图（带标题的那张）：评论区是挂在讨论组里第 1 张图的转发下面的，删第 1 张会把整条评论串一起删掉，找不回来；删第 2 张往后的图没事
- 千万别把一台的 `*.session` 文件拷到另一台，会把登录顶掉（AuthKeyDuplicatedError），两台都登不上；每台都要自己扫码登录
