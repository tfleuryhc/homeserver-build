import os

import caldav

try:
    client = caldav.DAVClient(
        url="https://caldav.icloud.com/",
        username=os.environ["ICLOUD_USER"],
        password=os.environ["ICLOUD_APP_PASSWORD"],
    )
    for c in client.principal().calendars():
        print("calendar:", getattr(c, "name", None) or c.url)
except Exception as e:
    print("failed:", type(e).__name__, str(e)[:200])
