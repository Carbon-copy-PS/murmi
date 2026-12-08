module.exports = {
  apps: [
    {
      name: "hear-backend",
      cwd: "./backend",
      script: ".venv/bin/uvicorn",
      // Trust X-Forwarded-Proto/For only from nginx on this machine (pinned, not uvicorn's default).
      args: "app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1",
      interpreter: "none",
    },
  ],
};
