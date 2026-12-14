using VkBrowserClient;
using System.Text.Json;

const long chatId = 42;
const string confidential = "PrivateContent";
static MessageHistoryPage Page(int n, int? day) => new() {
    TotalCount=n, Items=day==null?[]:[new VkMessage {
        Id=101,FromId=123,IsOutgoing=false,Text=confidential,Photos=[],
        Date=DateTimeOffset.UnixEpoch.AddDays(day.Value)
    }]
};
var cases=0;
async Task Check(long peer, int code, int[] offsets, params MessageHistoryPage[] fixture)
{
    var calls=new List<int>();
    var result=await HistoryCheck.RunAsync(peer,(id,offset)=>{
        if (id!=chatId) throw new Exception("Wrong destination");
        calls.Add(offset);
        return Task.FromResult(fixture[calls.Count-1]);
    });
    if (result.ExitCode!=code || !calls.SequenceEqual(offsets) || JsonSerializer.Serialize(result.Payload).Contains(confidential))
        throw new Exception("Safety or pagination check failed");
    ++cases;
}
await Check(0,3,[]);
await Check((long)int.MaxValue+1,3,[]);
await Check((long)int.MinValue-1,3,[]);
await Check(chatId,0,[0,182],Page(183,5),Page(183,1));
await Check(chatId,0,[0],Page(1,1));
await Check(chatId,2,[0],Page(0,null));
await Check(chatId,2,[0,2],Page(3,3),Page(3,null));
await Check(chatId,2,[0,2],Page(3,3),Page(3,4));
await Check(chatId,0,[0,1],Page(2,3),Page(2,3));
Console.WriteLine($"{cases} offline checks passed.");
