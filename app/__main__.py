import uvicorn

if __name__ == "__main__":
    uvicorn.run("app.main:get_app", factory=True, host="0.0.0.0", port=8000)
