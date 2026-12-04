import { act, render, screen, waitFor } from "@testing-library/react";
import { OrgProvider, useOrg } from "@/lib/org-context";
import { apiFetch } from "@/lib/api";

jest.mock("next-auth/react", () => ({
  useSession: () => ({ data: { access_token: "tok" } }),
}));
jest.mock("@/lib/api", () => ({ apiFetch: jest.fn() }));
jest.mock("@/lib/toast", () => ({ toast: { warning: jest.fn() } }));

const mockedFetch = apiFetch as jest.Mock;
const ORG = { id: "org-1", name: "Cilam" };

function Probe() {
  const { organisations, loading, refetchOrgs } = useOrg();
  return (
    <div>
      <span data-testid="state">
        {loading ? "loading" : organisations.map((o) => o.name).join(",") || "empty"}
      </span>
      <button onClick={() => refetchOrgs({ silent: true })}>refetch</button>
    </div>
  );
}

describe("OrgProvider", () => {
  beforeEach(() => mockedFetch.mockReset());

  it("ignores a list loaded before signup created the organisation", async () => {
    // First request (made at sign-in) answers last, with the stale empty list.
    let resolveStale: (value: unknown) => void = () => {};
    const stale = new Promise((resolve) => (resolveStale = resolve));
    mockedFetch.mockImplementation((path: string) => {
      if (path !== "/organisations/") return Promise.resolve({});
      return mockedFetch.mock.calls.filter((c) => c[0] === "/organisations/")
        .length === 1
        ? stale
        : Promise.resolve([ORG]);
    });

    render(
      <OrgProvider>
        <Probe />
      </OrgProvider>
    );
    await act(async () => {
      screen.getByText("refetch").click();
    });
    await waitFor(() =>
      expect(screen.getByTestId("state").textContent).toBe("Cilam")
    );
    await act(async () => resolveStale([]));
    expect(screen.getByTestId("state").textContent).toBe("Cilam");
  });
});
