from fastapi import FastAPI

app = FastAPI(title="PayFlow")


@app.get("/health")
def health_check():
    return {"status": "ok", "service": "payflow"}