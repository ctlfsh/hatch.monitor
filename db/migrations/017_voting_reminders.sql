-- 014 accepted any short quote with a reminder to vote in it, also "Go vote Republican". Now the reminder and
-- ordinary voting words are removed, and nothing may be left.
CREATE OR REPLACE FUNCTION is_voting_reminder(quote text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    WITH reminder AS (
        SELECT regexp_replace(lower(quote),
            '\m(get out and vote|get out the vote|go vote|remember to vote|don.?t forget to vote'
            '|make (a|your) plan to (get out and )?vote|(if you )?haven.?t voted( yet)?|(today|tomorrow) is election day'
            '|cast your (vote|ballot)|exercise your right to vote)\M', ' # ', 'g') AS rest
    ), cleared AS (
        SELECT rest, regexp_replace(rest,
            '\m(today|tomorrow|now|this|in|on|by|at|the|your|you|and|or|to|for|a|an|is|are|it|please|early|person|mail'
            '|election|elections|day|midterm|primary|general|local|state|federal|special|november|december|january'
            '|february|march|april|may|june|july|august|september|october|monday|tuesday|wednesday|thursday|friday'
            '|saturday|sunday|polls?|polling|place|location|open|close|until|from|find|register|registered|registration'
            '|deadline|every|vote|voice|heard|make|be|sure|counts?|matters?|[0-9]+(st|nd|rd|th)?|am|pm)\M|[^a-z]', ' ', 'g') AS other
        FROM reminder
    )
    SELECT COALESCE((SELECT rest LIKE '%#%' AND btrim(other) = '' FROM cleared), false)
$$;

REFRESH MATERIALIZED VIEW mv_latest_sentiment;
REFRESH MATERIALIZED VIEW mv_partisan_over_time;
