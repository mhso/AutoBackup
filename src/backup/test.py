import os
import asyncio
import asyncssh
import json

with open("../../secrets.json", "r", encoding="utf-8") as fp:
    data = json.load(fp)

password = data["ssh_pass"]

async def run():
    await asyncssh.scp("../../log.log", "192.168.0.225:/home/mikkel/backup.log", username="mikkel", passphrase=password)

asyncio.run(run())
