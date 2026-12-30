# QQ 梨梨 on Altare

LLBot (direct protocol) + lili bridge in one image. OneBot only listens on 127.0.0.1 inside the container; only the LLBot WebUI port 3080 is exposed.

## Altare settings
- Image: ghcr.io/lwe52/lili-qq-altare:latest
- Port: 3080
- Data folder: /data
- Variables:
  - OWNER_QQ: owner's main QQ number
  - NTQQ_ACCOUNT: bot QQ number (optional, for quick login)
  - LLBOT_AUTH_TOKEN: from https://auth.luckylillia.com
  - WEBUI_TOKEN: WebUI password (letters/digits)
  - ONEBOT_WS_TOKEN: long random string
  - LLM_API_KEY: Bailian API key

First start: open the app HTTPS address, log in to WebUI, scan QR to log in the bot QQ.
