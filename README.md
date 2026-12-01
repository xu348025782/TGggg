# Telegram 转发搬运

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
