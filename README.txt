Mafia Bot - Automatic recovery

Deploy mafia_bot.py and requirements.txt together. Keep BOT_TOKEN and OWNER_CHAT_ID.
For durable recovery on Render free, create a persistent PostgreSQL database (e.g. Neon)
and set DATABASE_URL in Render Environment to its private connection string, with SSL
as required by your database provider. Do not commit the URL to GitHub. The bot creates
its games table automatically. If DATABASE_URL is absent, local SQLite is used; its
files may be lost on Render free. Existing local games are not automatically migrated.
Use only one running bot instance per token and database.

Recovery: the current saved phase is republished on the same challenge card, with the
same roles, votes, actions, and sniper state. A fresh 30-second phase (10 seconds for
role reveal) starts after a successful Telegram edit. Pending final results are also
republished. No phase is resolved just because downtime elapsed.

Tests: python test_mafia.py (offline Telegram mocks and real SQLite). PostgreSQL and
live Render/Telegram deployment have not been integration-tested here.

Lobby: creator selects 15, 20 or 25 maximum players (default 20); minimum 5.
Once selected, the player limit is locked in saved state and the selection buttons disappear.
One police in every new game. One investigation per night for 5–15 initial players,
for 16–25: one target in odd rounds, two distinct targets in even rounds.
Unused chances do not carry over. Dead players remain in the initial count.
Existing games retain assigned roles; saved single-target investigations are compatible.

Night mafia ties: choose randomly among tied highest-vote living non-mafia players.
If only mafia are tied, no victim is selected. Doctor protection still applies;
no reroll if protected. Day ties are unchanged.

Admin notifications: set OWNER_CHAT_ID to the administrator's numeric Telegram user ID
(use /myid in the bot's private chat, and start the bot there first). Existing /start
and challenge-start notices remain enabled. Completed games send the administrator the
same HTML result card and official-channel button after public publication succeeds.
Failed final deliveries remain pending for the next process restart. A crash or timeout
after Telegram accepts a message but before the database records it may cause a duplicate.
No group/channel location is included. Tests are offline, not a live deployment.
