// L2/L3 operations for the helpdesk suite. Everything is read from the tables the L2 runtime already writes
// (runs, trace events, SQL actions, L3 queue, ticket activity) plus the Hermes Kanban board over WSL.
// The only writes are the human L3 desk's own actions: assign, note, resolve.
using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace L1Api;

public static partial class Ops
{
    const string RunSelect = """
        SELECT TOP {0} r.ID, r.TicketID, c.TicketNo, c.BriefDetails, c.FirstLastName, r.AttemptNo, r.ProcessStatus, r.IsActive,
               r.Route, r.ResponseType, r.ExecutionMode, r.JevReviewDecision, r.JevReviewConfidence, r.JevRiskScore, r.JevModel,
               r.LocalModelState, r.LocalModelPurpose, r.ClaimedOn, r.HeartbeatOn, r.CompletedOn, r.CreatedOn, r.ErrorMessage,
               r.EscalateToL3, r.IsResolved, r.RequiresUserInput,
               (SELECT COUNT(*) FROM dbo.Hermes_L2_SQL_Action_Trn_Tbl a WHERE a.RunID = CONVERT(varchar(36), r.ID)) AS SqlActions,
               (SELECT COUNT(*) FROM dbo.Hermes_Agent_Trace_Trn_Tbl t WHERE t.RunID = CONVERT(varchar(36), r.ID)) AS Events,
               (SELECT COUNT(*) FROM dbo.Hermes_Agent_Trace_Trn_Tbl t WHERE t.RunID = CONVERT(varchar(36), r.ID) AND t.EventType = 'jev_system_one') AS JevCalls,
               DATEDIFF(second, r.ClaimedOn, ISNULL(r.CompletedOn, GETDATE())) AS Seconds
        FROM dbo.Hermes_L2_Response_Trn_Tbl r
        LEFT JOIN dbo.Complaint_Mst_Tbl c ON c.ID = r.TicketID
        WHERE r.IsDeleted = 0
        """;

    public static Task<List<Dictionary<string, object?>>> Runs(string? q, int top = 200) => Db.H(string.Format(RunSelect, top) + """
         AND (@q IS NULL OR c.TicketNo LIKE '%' + @q + '%' OR c.BriefDetails LIKE '%' + @q + '%' OR r.Route LIKE '%' + @q + '%')
         ORDER BY ISNULL(r.HeartbeatOn, r.CreatedOn) DESC
        """, ("@q", string.IsNullOrWhiteSpace(q) ? null : q));

    public static async Task<Dictionary<string, object?>?> Run(string id)
    {
        var run = (await Db.H(string.Format(RunSelect, 1) + " AND CONVERT(varchar(36), r.ID) = @id", ("@id", id))).FirstOrDefault();
        if (run is null) return null;
        var detail = (await Db.H("""
            SELECT ProblemSummary, Findings, RootCause, Resolution, ReplyText, JevTriageJson, JevInvestigationJson, JevReviewJson,
                   JevTraceJson, JevKBCurationJson, ActionsTakenJson
            FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE CONVERT(varchar(36), ID) = @id
            """, ("@id", id))).First();
        foreach (var (k, v) in detail) run[k] = v;
        run["Events"] = await Events(id, null);
        run["Trail"] = await Trail(id);
        run["SqlActionList"] = await Db.H("""
            SELECT ActionNo, ActionType, OperationName, SchemaName, ObjectName, DatabaseName, Purpose, Status, RowsAffected,
                   StartedOn, CompletedOn, LEFT(SqlText, 1500) AS SqlText, ErrorMessage
            FROM dbo.Hermes_L2_SQL_Action_Trn_Tbl WHERE RunID = @id AND IsDeleted = 0 ORDER BY ActionNo
            """, ("@id", id));
        return run;
    }

    // Trace events for a run, oldest first; `since` makes it a cheap live poll.
    public static Task<List<Dictionary<string, object?>>> Events(string runId, DateTime? since) => Db.H("""
        SELECT TOP 600 ID, EventType, ToolName, Name, Model, Provider, Status, DurationMs, EventOn, ErrorMessage,
               LEFT(ArgsJson, 1200) AS ArgsJson, CASE WHEN ToolName = 'WORLD_WALK_TRAIL' THEN NULL
                    WHEN EventType = 'jev_system_one' THEN LEFT(ResultJson, 6000) -- whole decision: the console draws its probabilities
                    ELSE LEFT(ResultJson, 1500) END AS ResultJson
        FROM dbo.Hermes_Agent_Trace_Trn_Tbl
        WHERE RunID = @r AND IsDeleted = 0 AND (@s IS NULL OR EventOn > @s)
          AND EventType NOT IN ('compute_sample', 'lmstudio_sample', 'trace_context')
        ORDER BY EventOn, ID
        """, ("@r", runId), ("@s", since));

    public static async Task<JsonNode?> Trail(string runId)
    {
        var row = (await Db.H("""
            SELECT TOP 1 ResultJson FROM dbo.Hermes_Agent_Trace_Trn_Tbl
            WHERE RunID = @r AND ToolName = 'WORLD_WALK_TRAIL' ORDER BY EventOn DESC
            """, ("@r", runId))).FirstOrDefault();
        try { return row?["ResultJson"] is string s ? JsonNode.Parse(s) : null; } catch { return null; }
    }

    // "Live" is intentionally active-only. A completed run is history and must never be
    // substituted into the Follow Live surface, otherwise the operator sees replay presented as live state.
    public static async Task<Dictionary<string, object?>?> LiveRun() => (await Db.H(string.Format(RunSelect, 1) +
        " AND r.IsActive = 1 ORDER BY ISNULL(r.HeartbeatOn, r.CreatedOn) DESC")).FirstOrDefault();

    public static async Task<object> Overview()
    {
        var counts = (await Db.H("""
            SELECT
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl c WHERE ISNULL(c.IsDeleted,0) = 0 AND c.Status <> 'Closed' AND ISNULL(c.AskStatus,'') <> 'Ask'
                 AND NOT EXISTS (SELECT 1 FROM dbo.Hermes_L2_Response_Trn_Tbl r WHERE r.TicketID = c.ID AND r.IsDeleted = 0)) AS NewTickets,
              (SELECT COUNT(*) FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE IsDeleted = 0 AND IsActive = 1) AS ActiveRuns,
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0 AND AskStatus = 'Ask') AS WaitingOnRequester,
              (SELECT COUNT(*) FROM dbo.Hermes_L3_Escalation_Trn_Tbl WHERE IsDeleted = 0 AND ISNULL(L3Status,'Open') <> 'Resolved') AS L3Open,
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0 AND Status <> 'Closed') AS OpenTickets,
              (SELECT COUNT(*) FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE IsDeleted = 0 AND CompletedOn >= DATEADD(hour, -24, GETDATE())) AS RunsLast24h,
              (SELECT COUNT(*) FROM dbo.L1_Chat_Session_Tbl WHERE CreatedOn >= DATEADD(hour, -24, GETDATE())) AS ChatsLast24h,
              (SELECT MAX(ClaimedOn) FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE IsDeleted = 0) AS LastClaimOn,
              (SELECT COUNT(*) FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'jev_system_one' AND EventOn >= DATEADD(hour, -24, GETDATE())) AS JevCallsLast24h,
              (SELECT COUNT(*) FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'post_api_request' AND EventOn >= DATEADD(hour, -24, GETDATE())) AS ModelCallsLast24h,
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0 AND Status = 'Closed' AND ModifiedOn >= DATEADD(hour, -24, GETDATE())) AS ResolvedLast24h,
              (SELECT COUNT(*) FROM dbo.Hermes_L3_Escalation_Trn_Tbl WHERE IsDeleted = 0 AND EscalatedOn >= DATEADD(hour, -24, GETDATE())) AS L3OpenedLast24h,
              (SELECT COUNT(*) FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE IsDeleted = 0 AND CreatedOn >= DATEADD(hour, -24, GETDATE())
                 AND (ErrorMessage IS NOT NULL OR UPPER(ISNULL(ProcessStatus,'')) = 'FAILED')) AS FailedRunsLast24h
            """)).First();
        // Every open ticket with its owner lane and hours since last progress; the command centre plots them all.
        var attention = await Db.H("""
            SELECT TOP 300
              CONVERT(varchar(36), c.ID) AS ID, c.TicketNo, c.BriefDetails, c.Priority, c.Status, c.AskStatus,
              c.CreatedOn, p.LastProgressOn,
              DATEDIFF(hour, c.CreatedOn, GETDATE()) AS AgeHours,
              DATEDIFF(hour, p.LastProgressOn, GETDATE()) AS StalledHours,
              r.RunID,
              CASE
                WHEN l.HasOpenL3 = 1 THEN 'L3 attention'
                WHEN r.IsActive = 1 THEN 'L2 working'
                WHEN ISNULL(c.AskStatus,'') = 'Ask' THEN 'Waiting on requester'
                WHEN r.RunID IS NULL THEN 'Unclaimed'
                ELSE 'No active work'
              END AS AttentionState
            FROM dbo.Complaint_Mst_Tbl c
            OUTER APPLY (
              SELECT TOP 1
                CONVERT(varchar(36), rr.ID) AS RunID,
                rr.IsActive,
                COALESCE(rr.HeartbeatOn, rr.CompletedOn, rr.ClaimedOn, rr.CreatedOn) AS LastRunOn
              FROM dbo.Hermes_L2_Response_Trn_Tbl rr
              WHERE rr.TicketID = c.ID AND rr.IsDeleted = 0
              ORDER BY COALESCE(rr.HeartbeatOn, rr.CompletedOn, rr.ClaimedOn, rr.CreatedOn) DESC
            ) r
            OUTER APPLY (
              SELECT MAX(a.CreatedOn) AS LastActivityOn
              FROM dbo.Hermes_Ticket_Activity_Trn_Tbl a
              WHERE a.IsDeleted = 0 AND a.TicketID = CONVERT(varchar(36), c.ID)
            ) a
            OUTER APPLY (
              SELECT CASE WHEN EXISTS (
                SELECT 1 FROM dbo.Hermes_L3_Escalation_Trn_Tbl e
                WHERE e.IsDeleted = 0
                  AND CONVERT(varchar(36), e.TicketID) = CONVERT(varchar(36), c.ID)
                  AND ISNULL(e.L3Status,'Open') <> 'Resolved'
              ) THEN 1 ELSE 0 END AS HasOpenL3
            ) l
            OUTER APPLY (
              SELECT MAX(v.At) AS LastProgressOn
              FROM (VALUES (c.CreatedOn), (c.ModifiedOn), (r.LastRunOn), (a.LastActivityOn)) v(At)
            ) p
            WHERE ISNULL(c.IsDeleted,0) = 0 AND c.Status <> 'Closed'
            ORDER BY
              CASE
                WHEN l.HasOpenL3 = 1 THEN 0
                WHEN r.RunID IS NULL THEN 1
                WHEN r.IsActive = 1 THEN 2
                WHEN ISNULL(c.AskStatus,'') = 'Ask' THEN 4
                ELSE 3
              END,
              DATEDIFF(hour, p.LastProgressOn, GETDATE()) DESC,
              c.CreatedOn
            """);
        var outcomes = await Db.H("""
            SELECT ISNULL(ResponseType, 'In progress') AS Label, COUNT(*) AS Count FROM dbo.Hermes_L2_Response_Trn_Tbl
            WHERE IsDeleted = 0 GROUP BY ResponseType ORDER BY COUNT(*) DESC
            """);
        var lm = (await Db.H("""
            SELECT TOP 1 EventOn, ResultJson FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'lmstudio_sample' ORDER BY EventOn DESC
            """)).FirstOrDefault();
        // Support flow, all time: conversations -> tickets -> each ticket's latest L2 outcome -> L3 state.
        var flow = (await Db.H("""
            SELECT
              (SELECT COUNT(*) FROM dbo.L1_Chat_Session_Tbl) AS Chats,
              (SELECT COUNT(*) FROM dbo.L1_Chat_Session_Tbl WHERE TicketNo IS NOT NULL) AS ChatsToTicket,
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0) AS Tickets,
              (SELECT COUNT(*) FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0 AND Status = 'Closed') AS TicketsClosed,
              (SELECT COUNT(*) FROM dbo.Hermes_L3_Escalation_Trn_Tbl WHERE IsDeleted = 0 AND ISNULL(L3Status,'Open') <> 'Resolved') AS L3Open,
              (SELECT COUNT(*) FROM dbo.Hermes_L3_Escalation_Trn_Tbl WHERE IsDeleted = 0 AND L3Status = 'Resolved') AS L3Resolved
            """)).First();
        var ticketOutcomes = await Db.H("""
            SELECT Label, COUNT(*) AS Count FROM (
              SELECT CASE WHEN r.ID IS NULL THEN 'UNCLAIMED' WHEN r.IsActive = 1 THEN 'ACTIVE' ELSE ISNULL(r.ResponseType, 'NO_OUTCOME') END AS Label
              FROM dbo.Complaint_Mst_Tbl c
              OUTER APPLY (SELECT TOP 1 rr.ID, rr.IsActive, rr.ResponseType FROM dbo.Hermes_L2_Response_Trn_Tbl rr
                           WHERE rr.TicketID = c.ID AND rr.IsDeleted = 0 ORDER BY rr.CreatedOn DESC) r
              WHERE ISNULL(c.IsDeleted,0) = 0
            ) x GROUP BY Label
            """);
        // Intake by day and hour for the last 7 days (timestamps are stored in plant time).
        var intake = await Db.H("""
            SELECT CONVERT(varchar(10), CONVERT(date, At), 23) AS Day, DATEPART(hour, At) AS Hour,
                   SUM(CASE WHEN Kind = 't' THEN 1 ELSE 0 END) AS Tickets, SUM(CASE WHEN Kind = 'c' THEN 1 ELSE 0 END) AS Chats
            FROM (
              SELECT CreatedOn AS At, 't' AS Kind FROM dbo.Complaint_Mst_Tbl WHERE ISNULL(IsDeleted,0) = 0 AND CreatedOn >= DATEADD(day, -6, CONVERT(date, GETDATE()))
              UNION ALL
              SELECT CreatedOn, 'c' FROM dbo.L1_Chat_Session_Tbl WHERE CreatedOn >= DATEADD(day, -6, CONVERT(date, GETDATE()))
            ) x GROUP BY CONVERT(date, At), DATEPART(hour, At)
            """);
        // Claim -> publish for every completed run in the last 30 days, and outcomes per day for 14 days.
        var durations = await Db.H("""
            SELECT DATEDIFF(second, ClaimedOn, CompletedOn) AS Seconds, ResponseType
            FROM dbo.Hermes_L2_Response_Trn_Tbl
            WHERE IsDeleted = 0 AND ClaimedOn IS NOT NULL AND CompletedOn IS NOT NULL AND CompletedOn >= DATEADD(day, -30, GETDATE())
            """);
        var daily = await Db.H("""
            SELECT CONVERT(varchar(10), CONVERT(date, CompletedOn), 23) AS Day, ISNULL(ResponseType, 'NO_OUTCOME') AS Label, COUNT(*) AS Count
            FROM dbo.Hermes_L2_Response_Trn_Tbl
            WHERE IsDeleted = 0 AND CompletedOn >= DATEADD(day, -13, CONVERT(date, GETDATE()))
            GROUP BY CONVERT(date, CompletedOn), ResponseType
            """);
        var hourly = await Db.H("""
            SELECT DATEDIFF(hour, EventOn, GETDATE()) AS HoursAgo,
                   SUM(CASE WHEN EventType = 'jev_system_one' THEN 1 ELSE 0 END) AS Jev,
                   SUM(CASE WHEN EventType = 'post_api_request' THEN 1 ELSE 0 END) AS Model
            FROM dbo.Hermes_Agent_Trace_Trn_Tbl
            WHERE EventOn >= DATEADD(hour, -24, GETDATE()) AND EventType IN ('jev_system_one', 'post_api_request')
            GROUP BY DATEDIFF(hour, EventOn, GETDATE())
            """);
        return new { counts, attention, outcomes, lmStudio = lm, activity = await Activity(40), live = await LiveRun(), flow, ticketOutcomes, intake, durations, daily, hourly };
    }

    // One feed across the suite: L2 runs, L3 changes, ticket activity, L1 conversations.
    public static async Task<List<Dictionary<string, object?>>> Activity(int top) => await Db.H($"""
        SELECT TOP {top} * FROM (
          SELECT r.CompletedOn AS At, 'l2' AS Lane, 'L2 published ' + ISNULL(r.ResponseType, '') AS Title, c.TicketNo, CONVERT(varchar(36), r.ID) AS RunID, c.BriefDetails AS Detail
            FROM dbo.Hermes_L2_Response_Trn_Tbl r JOIN dbo.Complaint_Mst_Tbl c ON c.ID = r.TicketID WHERE r.IsDeleted = 0 AND r.CompletedOn IS NOT NULL
          UNION ALL
          SELECT r.ClaimedOn, 'l2', 'L2 claimed', c.TicketNo, CONVERT(varchar(36), r.ID), c.BriefDetails
            FROM dbo.Hermes_L2_Response_Trn_Tbl r JOIN dbo.Complaint_Mst_Tbl c ON c.ID = r.TicketID WHERE r.IsDeleted = 0 AND r.ClaimedOn IS NOT NULL
          UNION ALL
          SELECT a.CreatedOn, CASE WHEN a.ActorType = 'Human' THEN 'l3' ELSE 'l2' END, a.ActivityType + ISNULL(' by ' + a.ActorName, ''), c.TicketNo, a.RunID, LEFT(a.NoteText, 200)
            FROM dbo.Hermes_Ticket_Activity_Trn_Tbl a JOIN dbo.Complaint_Mst_Tbl c ON CONVERT(varchar(36), c.ID) = a.TicketID WHERE a.IsDeleted = 0
          UNION ALL
          SELECT c.CreatedOn, 'l1', 'Ticket raised', c.TicketNo, NULL, c.BriefDetails FROM dbo.Complaint_Mst_Tbl c WHERE ISNULL(c.IsDeleted,0) = 0
          UNION ALL
          SELECT s.CreatedOn, 'l1', 'Conversation started', s.TicketNo, NULL, s.Title FROM dbo.L1_Chat_Session_Tbl s
        ) x WHERE At IS NOT NULL ORDER BY At DESC
        """);

    public static Task<List<Dictionary<string, object?>>> L3(string? status) => Db.H("""
        SELECT e.ID, e.TicketID, e.TicketNo, e.RunID, e.EscalationCategory,
               CASE WHEN e.L3Status IN ('InProgress', 'Assigned') THEN 'In progress' ELSE e.L3Status END AS L3Status, e.ProblemSummary, e.Findings, e.RootCause,
               e.SuggestedAction, e.ReplyText, e.EscalatedOn, e.AssignedToUserID, e.AssignedOn, e.L3Remarks, e.L3ResolutionSummary,
               e.ResolvedOn, e.ResolvedByUserID, c.BriefDetails, c.FirstLastName, c.EmailID, c.Status AS TicketStatus, a.Name AS Area
        FROM dbo.Hermes_L3_Escalation_Trn_Tbl e
        LEFT JOIN dbo.Complaint_Mst_Tbl c ON CONVERT(varchar(36), c.ID) = CONVERT(varchar(36), e.TicketID)
        LEFT JOIN dbo.Area_Mst_Tbl a ON a.ID = c.AreaID
        WHERE e.IsDeleted = 0 AND (@s IS NULL OR CASE WHEN e.L3Status IN ('InProgress', 'Assigned') THEN 'In progress' ELSE ISNULL(e.L3Status, 'Open') END = @s)
        ORDER BY CASE ISNULL(e.L3Status, 'Open') WHEN 'Open' THEN 0 WHEN 'Assigned' THEN 1 WHEN 'InProgress' THEN 1 ELSE 2 END, e.EscalatedOn DESC
        """, ("@s", string.IsNullOrWhiteSpace(status) ? null : status));

    // Human L3 actions. Resolving can close the ticket and leave a requester-visible note; the L2 run history is untouched.
    public static async Task<IResult> L3Act(string id, JsonObject body)
    {
        var row = (await L3(null)).FirstOrDefault(r => r["ID"]?.ToString()?.Equals(id, StringComparison.OrdinalIgnoreCase) == true);
        var actor = await Db.User(body["userId"]?.ToString());
        if (row is null || actor is null) return Results.BadRequest();
        var name = actor["FullName"]?.ToString() ?? actor["Name"]?.ToString();
        var action = body["action"]?.ToString();
        var text = body["text"]?.ToString()?.Trim();
        async Task Note(string type, string? note, bool visible) => await Db.Exec("""
            INSERT INTO dbo.Hermes_Ticket_Activity_Trn_Tbl (TicketID, RunID, ActivityType, ActorType, ActorName, NoteText, IsCustomerVisible, CreatedBy, Source)
            VALUES (@t, @r, @type, 'Human', @n, @note, @v, @u, 'L3-Desk')
            """, ("@t", row["TicketID"]?.ToString()), ("@r", row["RunID"]?.ToString()), ("@type", type), ("@n", name), ("@note", note), ("@v", visible), ("@u", actor["ID"]?.ToString()));
        switch (action)
        {
            case "assign":
                await Db.Exec("UPDATE dbo.Hermes_L3_Escalation_Trn_Tbl SET AssignedToUserID = @u, AssignedOn = GETDATE(), L3Status = 'InProgress', ModifiedOn = GETDATE() WHERE ID = @id",
                    ("@u", actor["ID"]?.ToString()), ("@id", id));
                await Note("Assignment", $"Picked up by {name}", false);
                break;
            case "note" when !string.IsNullOrEmpty(text):
                await Db.Exec("UPDATE dbo.Hermes_L3_Escalation_Trn_Tbl SET L3Remarks = ISNULL(L3Remarks + CHAR(10), '') + @x, ModifiedOn = GETDATE() WHERE ID = @id", ("@x", text), ("@id", id));
                await Note("Note", text, body["public"]?.GetValue<bool>() == true);
                break;
            case "resolve" when !string.IsNullOrEmpty(text):
                var closeTicket = body["closeTicket"]?.GetValue<bool>() == true;
                await Db.Exec("""
                    SET XACT_ABORT ON;
                    BEGIN TRY
                      BEGIN TRAN;
                      UPDATE dbo.Hermes_L3_Escalation_Trn_Tbl
                      SET L3Status = 'Resolved', L3ResolutionSummary = @x, ResolvedOn = GETDATE(),
                          ResolvedByUserID = @u, IsProcessed = 1, ModifiedOn = GETDATE()
                      WHERE ID = @id;

                      INSERT INTO dbo.Hermes_Ticket_Activity_Trn_Tbl
                        (TicketID, RunID, ActivityType, ActorType, ActorName, NoteText, IsCustomerVisible, CreatedBy, Source)
                      VALUES (@t, @r, 'Resolution', 'Human', @n, @x, 1, @u, 'L3-Desk');

                      UPDATE dbo.Complaint_Mst_Tbl
                      SET Status = CASE WHEN @close = 1 THEN 'Closed' ELSE Status END,
                          AskStatus = CASE WHEN @close = 1 THEN 'Enter' ELSE AskStatus END,
                          ReplyRemarks = @x,
                          ModifiedOn = GETDATE()
                      WHERE CONVERT(varchar(36), ID) = @t;
                      COMMIT;
                    END TRY
                    BEGIN CATCH
                      IF @@TRANCOUNT > 0 ROLLBACK;
                      THROW;
                    END CATCH
                    """,
                    ("@x", text), ("@u", actor["ID"]?.ToString()), ("@id", id), ("@t", row["TicketID"]?.ToString()),
                    ("@r", row["RunID"]?.ToString()), ("@n", name), ("@close", closeTicket));
                break;
            case "reopen":
                await Db.Exec("""
                    SET XACT_ABORT ON;
                    BEGIN TRY
                      BEGIN TRAN;
                      UPDATE dbo.Hermes_L3_Escalation_Trn_Tbl
                      SET L3Status = 'Open', ResolvedOn = NULL, ResolvedByUserID = NULL, IsProcessed = 0, ModifiedOn = GETDATE()
                      WHERE ID = @id;

                      UPDATE dbo.Complaint_Mst_Tbl
                      SET Status = CASE WHEN Status = 'Closed' THEN 'Enter' ELSE Status END,
                          AskStatus = 'Enter', ModifiedOn = GETDATE()
                      WHERE CONVERT(varchar(36), ID) = @t;

                      INSERT INTO dbo.Hermes_Ticket_Activity_Trn_Tbl
                        (TicketID, RunID, ActivityType, ActorType, ActorName, NoteText, IsCustomerVisible, CreatedBy, Source)
                      VALUES (@t, @r, 'Reopened', 'Human', @n, @note, 0, @u, 'L3-Desk');
                      COMMIT;
                    END TRY
                    BEGIN CATCH
                      IF @@TRANCOUNT > 0 ROLLBACK;
                      THROW;
                    END CATCH
                    """,
                    ("@id", id), ("@t", row["TicketID"]?.ToString()), ("@r", row["RunID"]?.ToString()), ("@n", name),
                    ("@note", $"Reopened by {name}"), ("@u", actor["ID"]?.ToString()));
                break;
            default:
                return Results.BadRequest();
        }
        var updated = (await L3(null)).FirstOrDefault(r => r["ID"]?.ToString()?.Equals(id, StringComparison.OrdinalIgnoreCase) == true);
        var ticket = await Tickets.One(row["TicketID"]?.ToString() ?? "");
        return Results.Ok(new { escalation = updated, ticket });
    }

    // Last `top` lines of a JSONL file, read from the tail so a large log costs the same as a small one.
    static async Task<object> TailJsonl(string name, string path, int top)
    {
        try
        {
            if (!File.Exists(path)) return new { name, available = false, records = Array.Empty<object>() };
            await using var fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite);
            var take = (int)Math.Min(fs.Length, 512 * 1024);
            fs.Seek(-take, SeekOrigin.End);
            var buf = new byte[take];
            await fs.ReadExactlyAsync(buf);
            var lines = System.Text.Encoding.UTF8.GetString(buf).Split([(char)10], StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries);
            var records = new List<object>();
            foreach (var line in lines.TakeLast(top))
            {
                try { records.Add(new { raw = line, data = JsonNode.Parse(line) }); }
                catch { records.Add(new { raw = line, data = (JsonNode?)null }); }
            }
            return new { name, available = true, records };
        }
        catch (Exception ex)
        {
            return new { name, available = false, records = Array.Empty<object>(), error = Db.Trim(ex.Message, 200) };
        }
    }

    // Same folder the engine writes to (Model_Bench/chitragupta_config.py data_dir); the installer sets CHITRAGUPTA_DATA machine-wide.
    static readonly string Data = Environment.GetEnvironmentVariable("CHITRAGUPTA_DATA") ?? (OperatingSystem.IsWindows()
        ? Path.Combine(Environment.GetEnvironmentVariable("PROGRAMDATA") ?? @"C:\ProgramData", "Chitragupta")
        : Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".chitragupta"));

    public static async Task<object> RuntimeLogs(int? take)
    {
        var top = Math.Clamp(take ?? 160, 20, 400);
        var sources = await Task.WhenAll(
            TailJsonl("Call trace", Path.Combine(Data, "calltrace", DateTime.Now.ToString("yyyy-MM-dd") + ".jsonl"), top),
            TailJsonl("Observer events", Path.Combine(Data, "trace", "events.jsonl"), top)
        );
        return new { at = DateTime.Now, sources };
    }

    public static async Task<object> Tools() => new
    {
        tools = await Db.H("""
            SELECT ToolName, COUNT(*) AS Calls, SUM(CASE WHEN Status = 'error' OR ErrorMessage IS NOT NULL THEN 1 ELSE 0 END) AS Errors,
                   AVG(CAST(DurationMs AS float)) AS AvgMs, MAX(DurationMs) AS MaxMs, MAX(EventOn) AS LastUsed
            FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'post_tool_call' AND ToolName IS NOT NULL GROUP BY ToolName ORDER BY COUNT(*) DESC
            """),
        jev = await Db.H("""
            SELECT ToolName AS Stage, COUNT(*) AS Calls, SUM(CASE WHEN Status = 'error' OR ErrorMessage IS NOT NULL THEN 1 ELSE 0 END) AS Errors,
                   AVG(CAST(DurationMs AS float)) AS AvgMs, MAX(EventOn) AS LastUsed
            FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'jev_system_one' GROUP BY ToolName ORDER BY COUNT(*) DESC
            """),
        models = await Db.H("""
            SELECT Model, Provider, COUNT(*) AS Calls, AVG(CAST(DurationMs AS float)) AS AvgMs, MAX(EventOn) AS LastUsed
            FROM dbo.Hermes_Agent_Trace_Trn_Tbl WHERE EventType = 'post_api_request' GROUP BY Model, Provider ORDER BY COUNT(*) DESC
            """),
        catalog = await Db.H("SELECT ActionCategory, ActionName, PermissionLevel, Description FROM dbo.Hermes_Agent_Action_Catalog_Mst_Tbl WHERE IsDeleted = 0"),
        sql = await Db.H("""
            SELECT TOP 60 a.ActionNo, a.ActionType, a.OperationName, a.ObjectName, a.Purpose, a.Status, a.RowsAffected, a.StartedOn,
                   DATEDIFF(millisecond, a.StartedOn, a.CompletedOn) AS Ms, a.RunID, c.TicketNo, a.ErrorMessage
            FROM dbo.Hermes_L2_SQL_Action_Trn_Tbl a LEFT JOIN dbo.Complaint_Mst_Tbl c ON CONVERT(varchar(36), c.ID) = a.TicketID
            WHERE a.IsDeleted = 0 ORDER BY a.StartedOn DESC
            """),
    };

    // ---------------------------------------------------------------- Kanban board (L2_Card_Tbl, owned by the engine)
    // The board UI renders epoch seconds as naive wall time (it strips the Z), and SQL timestamps are already IST wall time, so no offset.
    public static async Task<object> Board()
    {
        try
        {
            var rows = await Db.H("""
                SELECT c.ID, c.Title, c.Status, c.Assignee, c.Priority, c.Skills, c.Body,
                       DATEDIFF_BIG(second, '1970-01-01', c.CreatedOn) AS CreatedAt,
                       (SELECT TOP 1 DATEDIFF_BIG(second, '1970-01-01', r.StartedOn) FROM dbo.L2_Card_Run_Tbl r WHERE r.CardID = c.ID ORDER BY r.ID DESC) AS StartedAt,
                       (SELECT TOP 1 DATEDIFF_BIG(second, '1970-01-01', r.EndedOn) FROM dbo.L2_Card_Run_Tbl r WHERE r.CardID = c.ID AND r.EndedOn IS NOT NULL ORDER BY r.ID DESC) AS CompletedAt,
                       (SELECT TOP 1 r.Summary FROM dbo.L2_Card_Run_Tbl r WHERE r.CardID = c.ID AND r.Status IN ('crashed', 'timed_out', 'gave_up') ORDER BY r.ID DESC) AS LastFailure
                FROM dbo.L2_Card_Tbl c
                WHERE c.Status <> 'archived' AND (c.Status IN ('ready', 'running', 'blocked') OR c.CreatedOn >= DATEADD(day, -14, GETDATE()))
                ORDER BY c.CreatedOn
                """);
            var list = rows.Select(r => new
            {
                id = r["ID"]?.ToString(), title = r["Title"]?.ToString(), status = r["Status"]?.ToString(),
                assignee = r["Assignee"]?.ToString(), priority = r["Priority"]?.ToString(),
                createdAt = r["CreatedAt"] as long?, startedAt = r["StartedAt"] as long?, completedAt = r["CompletedAt"] as long?,
                error = r["LastFailure"]?.ToString(),
                skills = (r["Skills"]?.ToString() ?? "").Split(',', StringSplitOptions.RemoveEmptyEntries),
                body = Db.Trim(r["Body"]?.ToString(), 6000),
            }).ToList();
            var byStatus = list.GroupBy(t => t.status ?? "unknown").ToDictionary(g => g.Key, g => g.Count());
            var byAssignee = list.Where(t => !string.IsNullOrWhiteSpace(t.assignee)).GroupBy(t => t.assignee!)
                .ToDictionary(g => g.Key, g => g.GroupBy(t => t.status ?? "unknown").ToDictionary(s => s.Key, s => s.Count()));
            return new { available = true, tasks = list, stats = new { by_status = byStatus, by_assignee = byAssignee } };
        }
        catch { return new { available = false, tasks = Array.Empty<object>(), stats = (object?)null }; }
    }
}
