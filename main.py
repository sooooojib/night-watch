from fastapi import FastAPI

app = FastAPI(title="Night Watch")


@app.get("/health")
def health():
    return {"status": "ok"}
