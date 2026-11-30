// Connection state for the header. Pure so the rules can be unit-tested.

export type ConnectionView =
  | { kind: "connecting" }
  | { kind: "connected" }
  | { kind: "error_with_last_good"; code: string }
  | { kind: "error_no_data"; code: string };

export function describeConnection(input: {
  hasData: boolean;
  isLoading: boolean;
  errorCode: string | null;
}): ConnectionView {
  if (input.errorCode !== null) {
    return input.hasData
      ? { kind: "error_with_last_good", code: input.errorCode }
      : { kind: "error_no_data", code: input.errorCode };
  }
  if (!input.hasData) return { kind: "connecting" };
  return { kind: "connected" };
}

export const CONNECTION_COPY: Record<ConnectionView["kind"], string> = {
  connecting: "Connecting",
  connected: "Connected",
  error_with_last_good: "Connection error · showing last good snapshot",
  error_no_data: "Telemetry unavailable",
};
