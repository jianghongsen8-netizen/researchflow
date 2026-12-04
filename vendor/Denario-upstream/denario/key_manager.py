import os
from pydantic import BaseModel
from dotenv import load_dotenv

class KeyManager(BaseModel):
    ANTHROPIC: str | None = ""
    GEMINI: str | None = ""
    OPENAI: str | None = ""
    PERPLEXITY: str | None = ""
    SEMANTIC_SCHOLAR: str | None = ""

    def get_keys_from_env(self) -> None:

        load_dotenv()

        # [gateway-patch] 上游只认厂商官方变量名。补上我们自己的，否则网关 key
        # （写在 ASD_API_KEY / DENARIO_API_KEY 里）读不到，客户端会以
        # api_key=None 构造，然后在第一次调用时才炸——很难查。
        self.OPENAI           = (os.getenv("OPENAI_API_KEY")
                                 or os.getenv("DENARIO_API_KEY")
                                 or os.getenv("ASD_API_KEY"))
        self.GEMINI           = os.getenv("GOOGLE_API_KEY")
        self.ANTHROPIC        = os.getenv("ANTHROPIC_API_KEY") #not strictly needed
        self.PERPLEXITY       = os.getenv("PERPLEXITY_API_KEY") #only for citations
        self.SEMANTIC_SCHOLAR = os.getenv("SEMANTIC_SCHOLAR_KEY") #only for fast semantic scholar

    def __getitem__(self, key: str) -> str:
        return getattr(self, key)

    def __setitem__(self, key: str, value: str) -> None:
        setattr(self, key, value)
