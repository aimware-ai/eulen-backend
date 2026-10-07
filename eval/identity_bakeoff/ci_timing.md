# CI timing of the three clean runs (`namespace-profile-eulen`, one runner per candidate)

Suite step wall time in seconds (checkout, uv and the image pulls are inside it; the 45 s and 30 s
idle windows are part of the suite). GitHub run ids 37559002421, 37559343069, 37559692567.

| Candidate | Run 1 | Run 2 | Run 3 | Spread |
|---|---|---|---|---|
| supabase | 151 | 151 | 161 | 10 |
| keycloak | 176 | 154 | 165 | 22 |
| logto | 174 | 197 | 182 | 23 |

Every check returned the same verdict in all three runs: no flaky check for any candidate.
