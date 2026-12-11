# Klasso watcher: empty "shell" messages

A message reduced to the title bar / "Announcement" and similar shell lines is detected in code by `strip_shell`: not pushed, not marked seen, and its sig does not enter `conv_sigs`, so it is re-fetched next run. After 3 consecutive runs only the owner is alerted. Already-pushed messages are deduped by identity "conversation + sender + clock time".

While fetching, the watcher waits for and clicks "expand" buttons (`EXPAND_JS`, only buttons whose text is exactly "show more" / "read more"; it never sends or replies) and re-reads. Shell test = every line of the message body is a label such as Announcement / can-reply-privately / a time / a counter (short sentences are not shell). State: `shell_counts`. Messages marked `(edited)` are not blocked by identity dedupe.
