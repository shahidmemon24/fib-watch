FIB WATCHER ON GITHUB (free, no card, laptop can stay off)

1. Make a free GitHub account (github.com). Create a NEW repository named fibwatch, set it to PUBLIC (public repos get unlimited free run time; your bot key stays hidden in a secret, but the strategy code is visible).
2. Upload everything in this folder into it, including the hidden folder .github (easiest: on the repo page click Add file > Upload files and drag the whole folder contents in; if .github does not upload, use Add file > Create new file, type  .github/workflows/fibwatch.yml  as the name and paste the file's text).
3. Repo Settings > Secrets and variables > Actions > New repository secret:  name TELEGRAM_BOT_TOKEN , value = your bot key (type it there yourself, never in chat).
4. CLOSE the watcher on your laptop, then send "hello" to your bot in Telegram.
5. Actions tab > fibwatch > Run workflow. First run downloads prices (a few minutes). The bot messages you when it is linked.
It then runs by itself every 5 minutes, scanning every minute while it runs. Note: GitHub pauses scheduled runs after 60 days without activity in the repo; click Run workflow now and then, or tell me.
