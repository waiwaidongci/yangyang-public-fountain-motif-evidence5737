"""Failures shared by the command line and HTTP transports."""

class ServiceError(Exception):
    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details

    def response(self):
        body = {"error": {"code": self.code, "message": str(self)}}
        if self.details is not None:
            body["error"]["details"] = self.details
        return body
