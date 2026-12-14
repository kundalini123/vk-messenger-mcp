using VkBrowserClient;

internal static class HistoryCheck
{
    internal static async Task<(int ExitCode, object Payload)> RunAsync(
        long peerId, Func<long, int, Task<MessageHistoryPage>> fetch)
    {
        if (peerId is 0 or < int.MinValue or > int.MaxValue)
            return (3, new { ok=false, error="invalid_peer" });

        var last = await fetch(peerId, 0);
        if (last.Items.Count != 1 || last.TotalCount <= 0)
            return (2, new { ok=false, error="history_empty" });

        var first = last.TotalCount == 1 ? last : await fetch(peerId, last.TotalCount - 1);
        if (first.Items.Count != 1)
            return (2, new { ok=false, error="history_start_unavailable" });

        var start = first.Items.Single().Date;
        var end = last.Items.Single().Date;
        if (start == DateTimeOffset.MinValue || end < start)
            return (2, new { ok=false, error="history_dates_invalid" });

        return (0, new { ok=true, peerId, count=last.TotalCount, start, end,
                         stable=first.TotalCount == last.TotalCount });
    }
}
