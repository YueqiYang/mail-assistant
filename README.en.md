# Mail Assistant

[简体中文](README.md) | **English**

A Windows workspace for Gmail, Google Calendar, Google Tasks, literature recommendations, and work conversations powered by your signed-in Codex account.

**Source version: 3.0.21** · [Release history](CHANGELOG.md) · [GitHub Releases](https://github.com/YueqiYang/mail-assistant/releases)

## Features

- Identify incoming messages that need a reply, add and verify Gmail stars, and notify you about newly starred messages.
- Identify dated actions for Google Calendar and undated actions for Google Tasks. Review proposed changes before confirming them.
- View and manage calendar events and tasks in daily, weekly, monthly, and undated views.
- Filter academic papers from email subscriptions and desktop Zotero feeds, with cross-source deduplication and keyword search.
- Search mail, tasks, calendar events, and saved literature through work chat. Chat can prepare calendar and task operations for your confirmation.
- Attach images and documents to chat, or paste an image. Up to five attachments, totaling 15 MB, are supported per message. Documents use extracted text; scanned PDFs currently need to be supplied as images.
- Refresh available models from the official local Codex client. Automatic selection follows that client's account default.
- Optionally synchronize scan records and literature results through your own Google Drive app-specific storage.
- Choose Chinese or English and light, dark, or system appearance in Settings.

## Current release

The repository provides **3.0.21 source code**. A Windows installer for 3.0.21 has **not** been built yet. Historical installers do not include all changes in this source version. Use the version and notes on each release when selecting a download.

## Requirements

- Windows 10/11 and Python 3.11 or later for running from source.
- Google Chrome.
- An official Codex desktop client or CLI with a signed-in account and access to the required models. Model availability and usage allowances depend on your account; automatic model selection does not guarantee access after a subscription expires.
- A Google account and your own Google Cloud OAuth **Desktop app** client configuration. Enable the Google APIs required by the features you use: Gmail, Calendar, Tasks, and optionally Drive.
- A working connection to those services.

## Run from source

From the repository directory:

```powershell
python -m pip install -r requirements.txt
python main.py --ui
```

In **Settings → Account and connections**:

1. Enter the Google email account you want to organize.
2. Select the OAuth Desktop app JSON downloaded from your own Google Cloud project and connect Google.
3. Sign in to Codex separately. If necessary, select the installed Codex executable.
4. Select the features and schedules you want to enable. The computer must remain on, signed in to Windows, and connected for scheduled checks to run.

The application creates local configuration and runtime files on first use. Do not copy another person's signed-in application folder or commit generated configuration, OAuth files, tokens, or account data.

## Everyday use

Use **Full check** to check enabled branches. The **Confirmation center** shows unfinished ranges and items requiring a decision. At a new scheduled check, older unfinished work can be merged into the new range while preserving completed progress. Delayed checks can still require catch-up confirmation.

You can create a calendar event or task while a scan is running. Existing-item modifications and deletions retain conflict protection. Calendar operations proposed in chat only run after you confirm the operation card; the assistant does not send email for you.

Restart the background application from the tray after updating its source. Closing the workspace window alone leaves the background running.

## Optional cross-device sync

Both devices must use the same Google account and OAuth clients belonging to the same Google Cloud project. Enable Drive API and grant the additional authorization on each device.

Sync shares scan/deduplication records, confirmed or dismissed items, and literature results. Chats, login credentials, source settings, language, and schedules remain local. The data is stored in the signed-in user's own Drive. Sync is optional and off by default.

This repository currently contains the Windows desktop source. An Android APK, if provided separately, has its own version and feature set.

## Documentation

- [English user guide](web/user-guide-en.html)
- [English account setup guide](web/account-guide-en.html)
- [Chinese user guide](使用教程.md)
- [Chinese account setup guide](账户登录与接入教程.md)
- [Changelog](CHANGELOG.md) — currently in Chinese, covering versions from 3.0.1 onward.

The HTML guides are also available inside the running application. GitHub shows their source; open the local HTML file in a browser to read it as a page. The README describes the current source; older guide details may lag behind it.

## Development

```powershell
python -m pip install pytest pypdf
python -m pytest tests
```

Some checks require Windows facilities or optional local dependencies. Tests should use fixtures rather than your live mailbox or calendar. Third-party packages bundled under `vendor/` retain their own license notices.

## Data and service access

Google authorization and Codex login are separate. Selected email, calendar, document, or image content is sent to the configured model for the requested analysis. Local chat history and application records are stored on your computer; chat attachment originals are temporary and are not retained with chat history.

Never publish `config.json`, `runtime/`, `accounts/`, OAuth client files, tokens, or personal scan data. Google and Codex access remains subject to the services' current policies, permissions, quotas, and availability.

## License

No separate open-source license has been granted for this project's own code. Public visibility does not itself grant a license to redistribute or modify it. Third-party components remain governed by their respective licenses.
