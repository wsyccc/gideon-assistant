+++
id = "course-notices"
title = "Extracurricular closure lookup + local model fallback (gmail.course_notices)"
summary = "Asked 「芭蕾课圣诞放不放假」 (is ballet off at Christmas): code first checks the family calendar and the institutions' closure mails and answers with sources; when the local model can't finish, a fallback graph gets the material and images, never claiming the mailbox can't be read."
expert = "gideon-dev"
paths = ["src/gideon/connectors/course_notices.py"]
design = ["docs/design/course-notices.md"]
tests = ["tests/test_course_notices.py", "services/feishu_bot/test_coursebreak.py", "services/feishu_bot/test_fallback.py"]
+++
- Mail is for Alex only, read-only (PEEK); institution addresses are in `[[course_mail]]` of `config/gmail_watch.toml`.
- Not fully read → ⛔ never say "there is certainly no notice"; the calendar is read, never changed.
- No fallback tier may say ⛔ "cannot access mail / calendar / photos"; say which step was not checked.
