# presentations-sync

This project generates presentation HTML from a feed and can publish the output to a remote location.

## Setup

1. Create a virtual environment and install dependencies if needed.
2. Set the required environment variables before running the scripts:

```bash
export QUICK_DEAL_FEED_URL="https://example.com/feed.xml"
export PRESENTATIONS_REMOTE_ROOT="/var/www/presentations/generated"
export PRESENTATIONS_SSH_HOST="your-host"
export PRESENTATIONS_SSH_USER="your-user"
export PRESENTATIONS_SSH_PASSWORD="your-password"
```

## Usage

```bash
python build_xml_presentation.py --id 12345
```

## Security notes

- Do not commit real credentials.
- Keep SSH credentials in environment variables or a local file outside the repository.
- The repository ignores local access files and environment files.
