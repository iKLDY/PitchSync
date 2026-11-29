# Changelog

## 2.1.3
- 🧹 **Temporary files are removed automatically:** the analysis cache (several GB per match) is deleted as soon as the export is done, when a new analysis starts, and when you close PitchSync

## 2.1.2
- ⚡ **Voice isolation is much faster:** the match is processed on all CPU cores in parallel, and parts without Arabic audio are skipped (about an hour → a few minutes)

## 2.1.1
- 🎙️ **Commentator voice isolation** for Arabic Stadium 5.1 (optional, on by default): AI keeps only the Arabic commentator's voice, so the crowd comes only from the 4K broadcast — no echo or "empty room" sound
- 🏟️ The centre speaker is filled with the 4K stadium sound where the English commentary is muted
- 📝 "What's new" now shows the real list of changes

## 2.0.0
- 🎯 **Sync fix:** recordings that start more than 30 minutes apart are now found — the whole files are searched automatically
- 🛡️ A single matching point is never trusted, and replays shown at other times are ignored
- ⚡ Matching is about 20× faster, and the time-left estimate follows the real speed
- 🖼️ Picture scan (kick-off / half-time) is now optional; ad detection is switched off for now
- 🔊 Dolby and HDR / SDR badges in the playback preview
- ✅ Visible tick boxes and a readable BETA badge
- 🔄 Auto-update, 💽 disk space check and 🏟️ Arabic Stadium 5.1 (beta)
