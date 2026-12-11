<!-- Generated: run bin/gideon-dev gen after editing config/*.toml. Do not edit by hand. -->
# Gideon capability catalog (injected by code into every Qwen call; sourced from config/*.toml, stored credential names added at runtime)

【Gideon 能力目录】(代码生成;判「缺能力」前先对照,有对应的先用现有工具查,⛔ 别向 Alex 要已存凭据;⛔ 没把相关能力都试过不许说不知道)
能力索引(65 个,`a.b=说明;c=说明` = a.b、a.c;用到哪个,系统会先给你它的使用卡,也可调 gideon_catalog_detail 看整张卡):
- hosts.reachability=Which machines are online (TCP);wifi_set_channel=Change router 2.4G channel (1/6/11);pkg_upgrade=Upgrade a package on rusty / server
- home.overview=Whole-home overview incl. indoor temp
- netsec.status=Home network security scan status
- ha.entity_state=Current state of one HA entity;find_entities=Find HA entities by name / domain;presence=Who is home;say_room=Speak Chinese on the occupied room speaker;echo_announce=Speak English on the office Echo;climate_set=Set Nest thermostat (18-26°C);cover_set=Open / close the living-room curtain
- notify.owner_push=Push a notification to Alex
- calendar.events=Family / school calendar events;create_event=Create a one-off event;create_recurring=Create a recurring event;delete_event=Delete a one-off event;delete_series=Delete a whole recurring series;school_day_sync=Sync school-day blocks with EXS;update_event=Edit an event (instance or series);cancel_occurrence=Cancel one instance of a series;move_occurrence=Move one instance of a series;to_utc=Rewrite a series in UTC (1-hour fix);audit_timezone=Find events off by 1 hour (tz);course_find=Find an extracurricular class
- school.day_status=Is Mia in school that day;calendar_snapshot=Next 400 days of EXS calendar;routine=Weekday of a regular school class;cache_search=Search cached school content first;exs_search=Live search of EXS portal notices;klasso_search=Live search of Klasso teacher posts;klasso_reply=Reply to a teacher in Klasso (Alex OKs)
- android.checkin_status=Wandou / Wukong check-in status
- muse.chat=Talk to Muse via Meta AI on MI 6;approve=Verify a Muse approval sheet, Allow;owner_confirm=Ask Alex via Lark card (Muse deals)
- nas.health=Synology health and backups
- web.search=Web search for public facts
- ubuntu.containers=Ubuntu4 container status
- idle.register=Register an item for resale;list=List resale items and status;floor_check=Does an offer meet the floor (yes/no);scrub_text=Check outgoing text for privacy leaks;record_sale=Muse reports a sale, Alex confirms
- invest.trades=Investment totals or trade list
- backlog.list=List open backlog items (numbered);show=One backlog item in detail;add=Create a backlog item (Alex approved);note=Add a note to a backlog item;reopen=Reopen a done / dropped item;drop=Drop a backlog item (with reason)
- queue.status=Dispatch queue order and pause state;add=Append items to the dispatch queue;insert_after=Insert items at a queue position;pause=Pause auto-dispatch;resume=Resume auto-dispatch
- dispatch.status=Dispatcher state, current and blocked
- feishu.recent_threads=Read recent bot chat threads (Alex)
- mcpgw.kill=Kill switch for the public MCP endpoint
- gmail.send_reply=Send an English email reply (Alex OKs);read_thread=Read a Gmail thread + past replies
- deals.search=Deals KB: offers and methods;track=Watch the cheapest buy path;untrack=Cancel a cheapest-path watch;tracks=List active cheapest-path watches
监看服务(38,a-{b|c}=a-b、a-c):netsec-{monitor|triage}、bark-server、ai-usage-exporter、tesla-{fleet-telemetry|token-refresh|cert-sync|charge-remind}、repo-autosync-server、sessions-sync、android-checkin-{gate|usbwatch}、service-health-server、calendar-tz-audit、school-calendar-watch、dispatch-queue、logship-{server|mac}、nasprune-server、diskclean-server、klasso-watch、gmail-watch、deals-{watch|kb-sweep|buy-track|kb-ingest}、convo-cal、exs-watch、feishu-bot、wifi-channel、gap-watch、doctor-run、swscan-fleet、idle-run、public-mcp、mcp-probe、findings-export、mycity-watch
数据源:exs-portal=EXS parent portal ;school-cache=School content cache ;klasso=Klasso class posts and teacher messages ;school-calendar=Official EXS school calendar ;family-calendar=iCloud family calendar ;home-assistant=Home Assistant entities and presence ;nas=Synology NAS health, volumes, shares, backups;hosts-network=Machine reachability and home network security scanning;deals-kb=Deals knowledge base ;web=Public web information 
要详情调工具 gideon_catalog_detail(item=能力 / 服务 / 数据源 id)。
