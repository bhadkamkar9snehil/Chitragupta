using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace L1Api;

public static partial class Ops
{
    // Read the observer outbox first. Its cursor advances only after the SQL commit.
    // A concurrent drain can therefore cause overlap, never a gap between the two reads.
    internal static async Task<(List<Dictionary<string, object?>> Rows, string? Warning)> PendingTrace(string runId)
    {
        var rows = new List<Dictionary<string, object?>>();
        var dir = Path.Combine(Data, "trace");
        var file = Path.Combine(dir, "events.jsonl");
        if (!File.Exists(file)) return (rows, "Local observer unavailable. Showing saved events.");
        try
        {
            var cursor = Path.Combine(dir, "drain_cursor.json");
            long offset = File.Exists(cursor)
                ? JsonNode.Parse(await File.ReadAllTextAsync(cursor))?["byte_offset"]?.GetValue<long>() ?? 0 : 0;
            await using var stream = new FileStream(file, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            var end = stream.Length;
            const int limit = 4 * 1024 * 1024;
            bool partial = offset < 0 || offset > end || end - offset > limit;
            if (partial) offset = Math.Max(0, end - limit);
            stream.Position = offset;
            var bytes = new byte[(int)(end - offset)];
            await stream.ReadExactlyAsync(bytes);
            var lines = Encoding.UTF8.GetString(bytes).Split('\n');
            for (int i = partial && offset > 0 ? 1 : 0; i < lines.Length - 1; i++)
            {
                if (string.IsNullOrWhiteSpace(lines[i])) continue;
                try
                {
                    using var doc = JsonDocument.Parse(lines[i]);
                    var e = doc.RootElement;
                    string? Read(string name) => e.TryGetProperty(name, out var val) && val.ValueKind != JsonValueKind.Null ? val.ToString() : null;
                    if (!runId.Equals(Read("run_id"), StringComparison.OrdinalIgnoreCase)) continue;
                    if (Read("trace_event_id") is not { Length: > 0 } id) { partial = true; continue; }
                    var usage = new Dictionary<string, object?>();
                    if (e.TryGetProperty("usage", out var u) && u.ValueKind == JsonValueKind.Object)
                        foreach (var p in u.EnumerateObject()) usage[p.Name] = p.Value.Clone();
                    foreach (var key in new[] { "profile_name", "finish_reason", "history_messages_dropped", "assistant_tool_call_count", "assistant_content_chars", "ttft_ms", "api_duration_ms" })
                        if (e.TryGetProperty(key, out var v)) usage[key] = v.Clone();
                    rows.Add(new()
                    {
                        ["ID"] = id, ["EventOn"] = Read("event_on_ist"), ["EventType"] = Read("event_type"),
                        ["TaskID"] = Read("task_id"), ["SessionID"] = Read("session_id"), ["TurnID"] = Read("turn_id"),
                        ["ToolCallID"] = Read("tool_call_id"), ["ApiRequestID"] = Read("api_request_id"),
                        ["ToolName"] = Read("tool_name") ?? Read("boundary"), ["Model"] = Read("model"),
                        ["Provider"] = Read("provider"), ["Status"] = Read("status"),
                        ["DurationMs"] = int.TryParse(Read("duration_ms"), out var duration) ? duration : null,
                        ["ArgsJson"] = Read("args"), ["ResultJson"] = Read("result"),
                        ["ErrorMessage"] = Read("error_message") ?? Read("error"),
                        ["UsageJson"] = JsonSerializer.Serialize(usage), ["Pending"] = true
                    });
                }
                catch (Exception ex) when (ex is JsonException or InvalidOperationException) { partial = true; }
            }
            return (rows, partial ? "Some pending records are unavailable. Refresh after the observer syncs." : null);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException or InvalidOperationException or FormatException)
        {
            return (rows, "Observer sync in progress or unavailable. Showing saved events.");
        }
    }

    // Also protect older SQL records written before the observer's structured redaction.
    static readonly Regex PrivateField = new(
        """(?i)("(?:authorization|cookie|password|pwd|api[_-]?key|secret|(?:refresh_|access_)?token|reasoning_content|encrypted_content)"\s*:\s*)("(?:\\.|[^"\\])*"|[^,}\s]+)""",
        RegexOptions.NonBacktracking);
    static readonly Regex Credential = new(
        """(?i)(?:bearer\s+[\w.+~/-]+=*|\b(?:password|pwd|api[_-]?key)\s*=\s*[^;\s]+|\bsk-[a-z0-9_-]{10,})""",
        RegexOptions.NonBacktracking);

    internal static void SanitizeTrace(Dictionary<string, object?> row)
    {
        foreach (var key in new[] { "ArgsJson", "ResultJson", "UsageJson", "ErrorMessage", "SqlText" })
        {
            if (row.GetValueOrDefault(key) is not string value) continue;
            if (value.StartsWith('"'))
                try { value = JsonSerializer.Deserialize<string>(value) ?? value; } catch (JsonException) { }
            value = Credential.Replace(PrivateField.Replace(value, "$1\"[REDACTED]\""), "[REDACTED]");
            if (value.Length > 32768 || value.Contains("[truncated", StringComparison.OrdinalIgnoreCase)) row["Truncated"] = true;
            row[key] = value.Length > 32768 ? value[..32768] : value;
        }
    }

    public static async Task<object?> Trace(string id)
    {
        var pending = await PendingTrace(id);
        var run = (await Db.H("""
            SELECT ID, ClaimedOn, CompletedOn, ProcessStatus, IsActive, ResponseType, ErrorMessage
            FROM dbo.Hermes_L2_Response_Trn_Tbl WHERE ID = @r AND IsDeleted = 0
            """, ("@r", id))).FirstOrDefault();
        if (run is null) return null;
        var events = await Db.H("""
            SELECT COALESCE(TraceEventID, ID) AS ID, EventType, EventOn, SessionID, TaskID, TurnID,
                   ToolCallID, ApiRequestID, ToolName, Model, Provider, Status, DurationMs, ErrorMessage,
                   ArgsJson, ResultJson, UsageJson
            FROM dbo.Hermes_Agent_Trace_Trn_Tbl
            WHERE RunID = @r AND IsDeleted = 0 ORDER BY EventOn, ID
            """, ("@r", id));
        var actions = await Db.H("""
            SELECT ID, ActionNo, OperationName, ObjectName, DatabaseName, Purpose, Status, RowsAffected,
                   StartedOn, CompletedOn, SqlText, ErrorMessage
            FROM dbo.Hermes_L2_SQL_Action_Trn_Tbl WHERE RunID = @r AND IsDeleted = 0 ORDER BY ActionNo
            """, ("@r", id));
        var merged = events.Concat(pending.Rows).DistinctBy(e => e["ID"]?.ToString(), StringComparer.OrdinalIgnoreCase).ToList();
        foreach (var row in merged.Concat(actions).Append(run)) SanitizeTrace(row);
        return new { run, events = merged, actions, warning = pending.Warning, sampledAt = DateTimeOffset.UtcNow };
    }
}
