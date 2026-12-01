import asyncio, getpass, os
import qrcode
from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError

async def main():
    api_id = int(os.environ['TG_API_ID'])
    api_hash = os.environ['TG_API_HASH']
    client = TelegramClient('copy_listener', api_id, api_hash)
    await client.connect()
    if await client.is_user_authorized():
        me = await client.get_me()
        print('已经登上了：' + str(me.id), flush=True)
        await client.disconnect()
        return
    qr = await client.qr_login()
    url = qr.url
    print('扫下面这个码（手机 Telegram → 设置 → 设备 → 关联桌面设备）：', flush=True)
    print('', flush=True)
    code = qrcode.QRCode(border=2)
    code.add_data(url)
    code.make()
    code.print_ascii(invert=True)
    print('', flush=True)
    print('等扫码…', flush=True)
    try:
        ok = await qr.wait(timeout=300)
    except asyncio.TimeoutError:
        print('码过期了，重新跑一遍这个命令', flush=True)
        await client.disconnect()
        return
    except SessionPasswordNeededError:
        print('你开了两步验证，扫完码还要输一次验证密码。', flush=True)
        pwd = getpass.getpass('请输入两步验证密码：')
        await client.sign_in(password=pwd)
        me = await client.get_me()
        print('扫码登录成功：' + str(me.id), flush=True)
        await client.disconnect()
        return
    if ok:
        me = await client.get_me()
        print('扫码登录成功：' + str(me.id), flush=True)
    else:
        print('扫码失败', flush=True)
    await client.disconnect()

asyncio.run(main())
