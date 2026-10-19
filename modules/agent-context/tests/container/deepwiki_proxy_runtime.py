"""Exercise upstream chat, RAG and embedder constructors without network access."""

import inspect
import os
import socket


def deny_network(*args, **kwargs):
    raise AssertionError("Client construction attempted network access")


def main():
    socket.socket.connect = deny_network
    os.environ["OPENAI_API_KEY"] = "fixture-not-a-secret"
    os.environ.pop("OPENAI_BASE_URL", None)

    from adalflow.components.model_client.openai_client import OpenAIClient as UpstreamClient
    from api.clients import OpenAIClient
    from api.chat import ChatStreamer
    from api.config import get_embedder, get_model_config

    default = OpenAIClient()
    assert str(default.sync_client.base_url).rstrip("/") == "https://api.openai.com/v1"
    os.environ["OPENAI_BASE_URL"] = "https://proxy.example.invalid/v1"
    config = get_model_config("openai")
    chat = ChatStreamer.create(provider="openai", model_config=config["model_kwargs"])
    # RAG creates the provider's model_client directly, independently of chat.
    rag_client = config["model_client"]()
    embedder = get_embedder(embedder_type="openai")
    for client in (chat.client, rag_client, embedder.model_client):
        assert str(client.sync_client.base_url).rstrip("/") == os.environ["OPENAI_BASE_URL"]
        assert str(client.init_async_client().base_url).rstrip("/") == os.environ["OPENAI_BASE_URL"]

    explicit = "https://explicit.example.invalid/v1"
    assert str(OpenAIClient(base_url=explicit).sync_client.base_url).rstrip("/") == explicit
    # Preserve the upstream positional constructor as well as keyword callers.
    args = []
    for name, parameter in inspect.signature(UpstreamClient.__init__).parameters.items():
        if name == "self":
            continue
        if name == "base_url":
            args.append(explicit)
            break
        assert parameter.default is not inspect.Parameter.empty
        args.append(parameter.default)
    assert str(OpenAIClient(*args).sync_client.base_url).rstrip("/") == explicit
    print("DeepWiki chat, RAG, embeddings, async clients and explicit URL preservation passed")


if __name__ == "__main__":
    main()
