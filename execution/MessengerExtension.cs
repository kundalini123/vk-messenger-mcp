using System.Text.Json;
using System.Globalization;

namespace VkBrowserClient;

// Compiled inside the pinned library. Only the messenger operations below are exposed.
public static class MessengerExtension
{
    static string N(long n) => n.ToString(CultureInfo.InvariantCulture);
    public static async Task<JsonElement> ReadAsync(this VkClient client,string op,long peer,
        int limit,int offset,long message,long[] lookup,CancellationToken cancel)
    {
        if (limit is < 1 or > 200 || offset<0 || (op!="chats" && peer==0)) throw new ArgumentException();
        var api=await client.RequireApiAsync(cancel);
        var p=new Dictionary<string,string> { ["extended"]="1", ["fields"]="first_name,last_name,name" };
        switch (op)
        {
            case "history":
                p["peer_id"]=N(peer);
                goto case "chats";
            case "chats":
                p["count"]=N(limit); p["offset"]=N(offset);
                break;
            case "pinned":
                p["peer_ids"]=N(peer);
                break;
            case "authors" when lookup.Length is >=1 and <=100 && lookup.All(id=>id>0):
                p["peer_id"]=N(peer); p["conversation_message_ids"]=string.Join(",",lookup);
                break;
            case "one" when message>0:
                p["peer_id"]=N(peer); p["conversation_message_ids"]=N(message);
                break;
            case "byid" when message>0:
                p["peer_id"]=N(peer); p["message_ids"]=N(message);
                break;
            default: throw new ArgumentException();
        }
        var method=op switch {
            "chats"=>"messages.getConversations", "pinned"=>"messages.getConversationsById",
            "history"=>"messages.getHistory","one" or "authors"=>"messages.getByConversationMessageId",
            "byid"=>"messages.getById", _=>throw new ArgumentException()
        };
        using var doc=await api.CallAsync(method,p,cancel);
        await client.PersistSessionAsync(cancel);
        var data=VkWebApi.GetResponseOrThrow(doc,method);
        if (op=="authors")
        {
            var names=new Dictionary<string,JsonElement>();
            foreach (var tag in new[]{"profiles","groups"})
                if (data.TryGetProperty(tag,out var list)) names[tag]=list.Clone();
            return JsonSerializer.SerializeToElement(names);
        }
        return data.Clone();
    }

    public static async Task<long> DeliverAsync(this VkClient client,long peer, string text,
        string[] paths,bool asDocument,int dedupe,long reply,long source,long[] ids,CancellationToken cancel)
    {
        if (peer==0 || dedupe<=0 || paths.Length>10 || ids.Length>100 ||
            (text.Length==0 && paths.Length==0 && ids.Length==0) ||
            (ids.Length>0 && (source==0 || reply!=0 || ids.Any(id=>id<=0)))) throw new ArgumentException();
        var files=new List<VkAttachmentSource>();
        foreach (var path in paths)
        {
            if (!Path.IsPathFullyQualified(path) || !File.Exists(path) || new FileInfo(path).LinkTarget!=null)
                throw new ArgumentException();
            var extension=asDocument?"":Path.GetExtension(path).ToLowerInvariant();
            files.Add(extension switch {
                ".jpg" or ".jpeg" or ".png" or ".webp"=>VkAttachmentSource.Photo(path),
                ".ogg" or ".opus"=>VkAttachmentSource.Document(path,VkDocType.AudioMessage),
                _=>VkAttachmentSource.Document(path)
            });
        }
        var api=await client.RequireApiAsync(cancel);
        var refs=await AttachmentUploads.ResolveAllAsync(api,files,peer,null,cancel);
        if (refs.Count!=paths.Length || refs.Any(string.IsNullOrEmpty)) throw new InvalidDataException();
        Dictionary<string,string> p=new(){ ["peer_id"]=N(peer), ["random_id"]=N(dedupe) };
        if (text.Length!=0) p["message"]=text;
        if (refs.Count!=0) p["attachment"]=string.Join(",",refs);
        if (reply>0 || ids.Length>0)
            p["forward"]=JsonSerializer.Serialize(new {
                peer_id=reply>0 ? peer : source,
                conversation_message_ids=reply>0 ? new[]{reply} : ids,
                is_reply=reply>0
            });
        using var result=await api.CallAsync("messages.send",p,cancel);
        await client.PersistSessionAsync(cancel);
        return MessageParser.ParseSendResult(VkWebApi.GetResponseOrThrow(result,"messages.send"));
    }
}
