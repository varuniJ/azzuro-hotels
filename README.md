# Azzurro Hotels day runner

This is a local Python 3 hotel operations bot. It uses only the Python standard library and reads its private settings from `.env`.

## Run a practice day

1. In the challenge page, start a practice day.
2. Start the bot immediately from this folder:

   ```powershell
   python .\hotel_bot.py
   ```

3. Keep the terminal open while the day runs. Start the final run only after reviewing the practice result and making any needed changes.

The bot polls events, room state, bookings, and day status. It assigns suitable clean rooms, replies to messages, requests repairs, and starts cleaning when a cleaner is available. Requests are rate-limited to stay below the API's five-per-second limit.

## Notice handling and manual commands

Notices are printed in the terminal with their text. Since the API brief does not define the notice scenarios or any additional actions they might require, read each notice and use the command prompt in the running bot for supported actions:

```text
assign BOOKING_ID ROOM
clean ROOM
repair ROOM
reply MESSAGE_ID true|false topic1,topic2 "Your response"
help
```

For `reply`, valid topics are `room_problem`, `noise`, `late_arrival`, `early_checkin`, `refund`, `lost_property`, `safety`, and `question`. Set escalation to `true` for refund requests or possible harm. Do not promise refunds.

Room comments that specify an exact room or floor are used when selecting a room. The API's room list does not expose features such as elevator distance or noise level, so the bot cannot reliably infer those preferences from the available data.

## Security

Do not commit the API key or paste it into source code. `.env` is listed in `.gitignore`. The key shown in the original task was shared in chat; rotate it if the challenge provides a way to do so, then replace the local value in `.env`.