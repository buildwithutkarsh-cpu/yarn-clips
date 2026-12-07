# Yarn Clips MCP server: deploy on Render and use in Claude

`mcp_server.py` is a remote MCP server (streamable HTTP). It gives Claude three tools:

| Tool | What it does |
|---|---|
| `yarn_search` | Find clips by quote/dialogue |
| `yarn_clip_info` | Title, direct mp4 URL, thumbnail for one clip |
| `yarn_download` | Download the mp4 on the server and return a temporary download link |

## 1. Deploy on Render

1. Put this folder in a GitHub repo (it needs `app.py`, `mcp_server.py`, `requirements.txt`, `render.yaml`).
2. In Render: **New > Blueprint**, select the repo. It reads `render.yaml` and creates the service.
3. When it's live, open the service **Environment** tab and copy the generated `MCP_TOKEN`.
4. Check it: `https://<service>.onrender.com/health` should return `{"status":"ok"}`.

`render.yaml` uses Render's free plan. Free instances sleep after about 15 minutes idle and take up to a minute to wake, so the first connector call after a pause can time out. Just retry it, or open `/health` in a browser first to wake the service. For always-on, change `plan: free` to `plan: starter`. Saved clips live on Render's temporary disk and are deleted after `FILE_TTL_HOURS` (default 24) or on redeploy.

## 2. Add it to Claude as a connector

Settings > Connectors > **Add custom connector**

- Name: `Yarn Clips`
- URL: `https://<service>.onrender.com/mcp/<MCP_TOKEN>`

The token in the URL is the password, so don't share the URL. Leave any OAuth fields empty.

## 3. Use it in a plugin

Add this to the plugin's `.mcp.json` (clients that send headers can use the bearer form instead of the token-in-URL form):

```json
{
  "mcpServers": {
    "yarn-clips": {
      "type": "http",
      "url": "https://<service>.onrender.com/mcp",
      "headers": { "Authorization": "Bearer <MCP_TOKEN>" }
    }
  }
}
```

## 4. Try it

Ask Claude: "Find a Yarn clip of someone saying 'I'll be back' and download it." Claude calls `yarn_search`, then `yarn_download`, and gives you a link to the mp4.

## Troubleshooting

- **401 Unauthorized**: wrong or missing token in the URL or header.
- **Search returns nothing or video URL errors**: Yarn may have changed its markup or may be blocking Render's IPs. Check the Render logs, then adjust `parse_clip_page` / `parse_search_results` in `app.py`.
- **Download link 404**: the file expired or the service restarted. Call `yarn_download` again.

Clips are copyrighted film/TV footage. Check Yarn's terms and the rights holders' licences before using them in published videos.
