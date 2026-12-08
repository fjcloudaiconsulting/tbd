import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import SetupPage from "@/app/setup/page";
import { AuthProvider } from "@/components/auth/AuthProvider";
import { signInWithAccessToken } from "@/lib/api";

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>();
const pushMock = vi.fn();
const replaceMock = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: pushMock, replace: replaceMock }),
}));

function mockBackend(setupTokenRequired: boolean, registerStatus = 201) {
  fetchMock.mockImplementation(async (input) => {
    switch (String(input).split("/api/v1/auth/").at(-1)) {
      case "status":
        return Response.json({ needs_setup: true, setup_token_required: setupTokenRequired });
      case "register":
        return registerStatus === 201
          ? Response.json({}, { status: 201 })
          : Response.json(
            { detail: { message: "The setup token is missing or wrong.", code: "setup_token_invalid" } },
            { status: registerStatus },
          );
      case "login":
        return Response.json({ access_token: "setup-test-access-token" });
      case "me":
        return Response.json({ id: 1, org_id: 1, email: "founder@example.com" });
      case "refresh":
        return Response.json({ detail: "No session" }, { status: 401 });
      default:
        throw new Error(`Unexpected request to ${String(input)}`);
    }
  });
}

async function renderPage() {
  render(<AuthProvider><SetupPage /></AuthProvider>);
  await screen.findByRole("button", { name: /create admin account/i });
}

async function fillAndSubmit() {
  fireEvent.change(screen.getByLabelText(/username/i), { target: { value: "founder" } });
  fireEvent.change(screen.getByLabelText(/email/i), { target: { value: "founder@example.com" } });
  fireEvent.change(screen.getByLabelText(/^password$/i), { target: { value: "founder-pass-1" } });
  fireEvent.change(screen.getByLabelText(/confirm password/i), { target: { value: "founder-pass-1" } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /create admin account/i }));
  });
}

function registerBody() {
  const request = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/auth/register"))?.[1];
  expect(request?.method).toBe("POST");
  if (typeof request?.body !== "string") throw new Error("Missing register request body");
  return JSON.parse(request.body);
}

beforeEach(() => {
  fetchMock.mockReset();
  pushMock.mockReset();
  replaceMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
  signInWithAccessToken(null);
});

describe("/setup", () => {
  it("omits the token from the POST when setup does not require one", async () => {
    mockBackend(false);
    await renderPage();
    expect(screen.queryByLabelText(/setup token/i)).toBeNull();
    await fillAndSubmit();
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/dashboard"));
    expect(registerBody()).not.toHaveProperty("setup_token");
  });

  it("sends the bootstrap token in the actual register POST", async () => {
    mockBackend(true);
    await renderPage();
    const field = await screen.findByLabelText(/setup token/i);
    expect(field).toBeRequired();
    expect(field).toHaveAccessibleDescription(/SETUP_TOKEN value set on the server/i);
    fireEvent.change(field, { target: { value: "operator-token" } });
    await fillAndSubmit();
    await waitFor(() => expect(pushMock).toHaveBeenCalledWith("/dashboard"));
    expect(registerBody()).toEqual({
      username: "founder",
      email: "founder@example.com",
      password: "founder-pass-1",
      setup_token: "operator-token",
    });
  });

  it("focuses and marks the token field invalid when the server refuses setup", async () => {
    mockBackend(false, 403);
    await renderPage();
    await fillAndSubmit();

    expect(await screen.findByRole("alert")).toHaveTextContent(/setup token is missing or wrong/i);
    const field = screen.getByLabelText(/setup token/i);
    await waitFor(() => expect(field).toHaveFocus());
    expect(field).toHaveAttribute("aria-invalid", "true");
    expect(field).toHaveAccessibleDescription(/setup token is missing or wrong/i);
    expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/auth/login"))).toBe(false);
  });
});
