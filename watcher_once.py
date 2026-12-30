"""One pass of the Fib Watcher for GitHub Actions: scan, send any new alerts, answer waiting commands, save state, exit."""
import os, sys, time, traceback
from datetime import datetime, timezone
import watcher as w

def main():
    cfg = w.read_config()
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not tok:
        print("No TELEGRAM_BOT_TOKEN secret set."); sys.exit(1)
    cfg["bot_token"] = tok
    bot = w.Bot(tok)
    st = w.load_state()
    env_chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if env_chat:
        st["chat_id"] = int(env_chat)
    pending = bot.updates(st["offset"], wait=0)
    if st["chat_id"] is None:
        for u in reversed(pending):
            m = u.get("message")
            if m:
                st["chat_id"] = m["chat"]["id"]
                break
        if st["chat_id"] is None:
            print("Send the word hello to your bot, then run again."); sys.exit(0)
        bot.send(st["chat_id"], "Fib Watcher is now running in the cloud. Your chat number is %s. Optional: save it as a secret named TELEGRAM_CHAT_ID so a lost cache can never unlink you.\n\n%s" % (st["chat_id"], w.HELP))
    first_run = not st["alerted"]
    results = w.scan(cfg, st, bot, first_run)
    scanned = datetime.now(timezone.utc)
    t_end = time.time() + float(os.environ.get("LOOP_SECONDS", "270"))
    while True:
        handle(bot, st, cfg, results, scanned, pending)
        w.save_state(st)
        if time.time() + 60 > t_end:
            break
        time.sleep(max(1, 60 - (time.time() - scanned.timestamp())))
        results = w.scan(cfg, st, bot, False)
        scanned = datetime.now(timezone.utc)
        pending = bot.updates(st["offset"], wait=0)


def handle(bot, st, cfg, results, scanned, pending):
    for u in pending:
        st["offset"] = u["update_id"] + 1
        m = u.get("message") or {}
        if m.get("chat", {}).get("id") != st["chat_id"]:
            continue
        word = (m.get("text") or "").strip().lower().lstrip("/")
        try:
            if word in ("check", "c", "now", "refresh"):
                bot.send(st["chat_id"], w.check_text(results, cfg, scanned), html=True)
            elif word == "all":
                bot.send(st["chat_id"], w.check_text(results, cfg, scanned, show_all=True), html=True)
            else:
                bot.send(st["chat_id"], w.HELP)
        except Exception:
            traceback.print_exc()

if __name__ == "__main__":
    main()
