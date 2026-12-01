## What's new

- liNi saves direct profile details to an enabled memory skill before contacting the model. This fixes the FreeLLMAPI response that left `user-info` empty.
- Verified profiles can store education, phone and laptop details in separate fields. Existing full-profile skills carry over.

Install `liNi-Setup-Windows-x64.exe`. If you already have `user-info`, resend any details that were missed. To start fresh, ask liNi to create a skill called `user-info` that remembers personal details across chats. The optional `user-info.skill.json` asset is a blank skill definition. To import it manually, copy it into `%APPDATA%\ZYLO\zylo_skills` and approve it in Manage Skills.

Use `run skill user-info` to view your saved details.
