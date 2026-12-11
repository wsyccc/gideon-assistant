+++
id = "school-search"
title = "Read-only school search: school.exs_search / school.klasso_search"
summary = "Read-only keyword + date search over EXS announcements (+ PDF text) and Klasso (feed / notifications / previews); pure code; via friday CDP; login failures alert the owner only."
expert = "gideon-calendar"
paths = ["src/gideon/connectors/school_search.py"]
design = ["docs/design/school-search.md"]
tests = ["tests/test_school_search.py"]
+++
- EXS: `exs_watch` login + read-only query, paged (`partial`); in-page GraphQL passes `session.assert_read_only`.
- Klasso: passive capture of site APIs (`klasso_api.parse_site_bodies`) into a local cache; no innerText, no clicks.
- Login expired -> `klasso.ops` alert (daily dedupe); unreadable = failed, never "nothing"; keywords in English.
- Results go to the `school-cache` (Klasso: previews only). Details in the design doc.
