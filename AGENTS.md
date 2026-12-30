# mcpd for Open WebUI

- `functions/mcpd.py` is the filter that records chats. `functions/mcpd_feedback.py` is an Event function for thumbs.
  Open WebUI allows one type per file, and an admin imports each file on its own, so each one is complete.
- No `requirements:` line. The standard library and Open WebUI's own packages are enough.
- A hook returns what it was given and never raises: an error in `inlet` or `request` ends the chat.
- Hooks run on the server's event loop. They copy references and return. A thread cuts, packs and sends.
- `trace_of` in the filter and `_hash` in the feedback function must give the same id.
- Never start a line of code with `from utils`, `from apps`, `from main` or `from config`: Open WebUI rewrites these.
- mcpd replaces the whole span on each write, so a span keeps all its fields until its last write.

Release: raise `version:` in both headers and `VERSION`, push, tag `vX.Y.Z`, then update the two posts on openwebui.com.
