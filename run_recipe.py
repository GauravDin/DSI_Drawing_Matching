"""Run the local app with a reserved loopback port."""

import argparse
import errno
from http.client import HTTPConnection, HTTPException
import json
import socket

import uvicorn

from api import HOST, server_identity


def running_recipe(port):
    connection = HTTPConnection(HOST, port, timeout=0.7)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(512)) == server_identity()
    except (OSError, HTTPException, ValueError):
        return False
    finally:
        connection.close()


def reserve_port(preferred):
    for port in [*range(preferred, min(preferred + 10, 65536)), 0]:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((HOST, port))
            return listener.getsockname()[1], listener
        except OSError as error:
            listener.close()
            if port == 0 or (error.errno != errno.EADDRINUSE and getattr(error, "winerror", None) not in (10013, 10048)):
                raise
            if running_recipe(port):
                return port, None
    raise RuntimeError("No loopback port is available.")


class RecipeServer(uvicorn.Server):
    async def startup(self, sockets=None):
        await super().startup(sockets)
        if self.started:
            print(f"Open http://{HOST}:{self.config.port}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Start the local Harness Recipe app.")
    parser.add_argument("--port", type=int, default=8760)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")

    port, listener = reserve_port(args.port)
    if listener is None:
        print(f"Harness Recipe is already running. Open http://{HOST}:{port}")
        return 0
    with listener:
        server = RecipeServer(uvicorn.Config("api:app", host=HOST, port=port))
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            return 0
    return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
