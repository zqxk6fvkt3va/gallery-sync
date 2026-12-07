# gallery-sync

Scheduled photo-album watcher. Pulls new albums from one listing site and posts
each one to a private Telegram chat.

## Why documents instead of photos

Telegram recompresses every image sent as a *photo* (a 2.2 MB original arrives at
~370 KB). Sending the same bytes as a *document* keeps them bit-identical, and
`sendMediaGroup` accepts documents too - 10 per call - so a 100-photo album still
costs only 11 API calls.

## Layout

- `scripts/nsfw_monitor.py` - feed -> album -> photo ids -> image proxy
- `scripts/_tg.py` - delivery: paced calls, album batching, no re-encoding
- `scripts/_gh_state.py` - seen-set in `state/`, hashed ids only

## Secrets

| name | purpose |
|---|---|
| `BOT_TOKEN` | telegram bot token |
| `OWNER_ID` | the only chat allowed to receive anything |
| `STATE_TOKEN` | fine-grained PAT, Contents read & write |

<!-- 2026-12-07T21:47:51Z -->
