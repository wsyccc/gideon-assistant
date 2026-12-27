+++
id = "family-readonly"
title = "Read-only family member profile (grandma asks about Mia)"
summary = "A relative can only ask about one child via Elsa: listed read-only capabilities, writes and everything else refused; identity, group and list are in actors.toml, enforced in the executor."
expert = "gideon-dev"
paths = ["src/gideon/readonly.py"]
design = ["docs/design/family-readonly.md"]
tests = ["tests/test_readonly_profile.py", "services/feishu_bot/test_familyread.py"]
+++
- Profile = `[[profile]]` in `config/actors.toml` + the actor's `profile`; such people keep `can_invoke` false, and any entry that doesn't explicitly accept the read-only profile (`readonly_ok`) treats them as outsiders.
- Hard block in `core/executor.py` (calls `denial` in `src/gideon/readonly.py`): not `kind=read` or not in the profile's list → refused; ⛔ never rely on prompts.
- The family calendar is also filtered per entry (`readonly.visible_events`): only the child's and registered keyword matches are visible.
- Elsa uses a separate graph `family-read` (`familyread.py`): ⛔ no pending / button cards; in groups only @Elsa in registered groups.
- Before adding a capability to the list, check whether its output contains others' private data.
