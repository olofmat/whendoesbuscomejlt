# Bus 121 at Knektaparken

Watching JLT's bus 121 on weekday mornings so Olof knows when it will really
reach Knektaparken, and when to walk out to the stop.

## Trips and places

**Target trip**:
A line 121 trip towards Huskvarna/Gränna that is watched and notified about,
named by its scheduled time at Knektaparken (e.g. "the 07:30"). Each morning
has two: the main trip and the next trip.
_Avoid_: the bus, my bus

**Main trip**:
The target trip you intend to catch: the 07:30 unless another time is chosen.
_Avoid_: default trip, primary

**Next trip**:
The line 121 trip after the main trip, in case you miss the main one.
_Avoid_: backup, fallback, second bus

**Layover spot**:
Where the bus waits at Jönköping Resecentrum before its trip starts.
_Avoid_: Centralen, the station

**Stand**:
The departure stand at Jönköping Resecentrum where line 121 boards
(platform Y).
_Avoid_: platform, stop, Centralen

## Events

**Scheduled departure**:
The timetable time the target trip leaves the Stand (07:25 for the 07:30).
_Avoid_: departure (on its own)

**Departure**:
The moment the bus has moved 60 m from the Stand. The scheduled time doesn't
count; only the bus actually pulling out does.
_Avoid_: left the station, started, set off

**Arrival**:
The moment the bus comes within 40 m of Knektaparken platform A.
_Avoid_: reached the stop, came

## Notifications

**Live notification**:
The single phone notification for one target trip, kept up to date with the
estimated Arrival from when the bus logs on to the trip until it has arrived.
_Avoid_: alert, push, message

**Leave-now alert**:
The one vibration of the main trip's live notification, at Departure. The
next trip never has one.
_Avoid_: departure notification, alarm

**Problem message**:
A separate notification saying why the live notification can't be trusted
right now, such as missing GPS, a stale feed, or a bus that hasn't departed.
_Avoid_: error, warning, incident
