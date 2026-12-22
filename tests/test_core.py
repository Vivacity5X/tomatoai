import json
import unittest

from app import cosine, filter_sse_frame, redact


class GatewayCoreTests(unittest.TestCase):
    def test_redacts_phone_email_aadhaar_and_pan(self):
        result=redact("Call 9876543210, test@example.com, 1234 5678 9012, ABCDE1234F")
        self.assertEqual(result,"Call [PHONE], [EMAIL], [AADHAAR], [PAN]")

    def test_semantic_similarity_is_cosine(self):
        self.assertAlmostEqual(cosine([1,0],[1,0]),1.0)
        self.assertAlmostEqual(cosine([1,0],[0,1]),0.0)

    def test_sse_filter_removes_reasoning_but_preserves_content_and_usage(self):
        chunk={"choices":[{"delta":{"reasoning":"private thought","channel":"analysis","content":"public answer"},"finish_reason":None}],"usage":{"prompt_tokens":2,"completion_tokens":1}}
        output,usage,done=filter_sse_frame(["data: "+json.dumps(chunk)])
        parsed=json.loads(output.removeprefix("data: ").strip())
        self.assertEqual(parsed["choices"][0]["delta"],{"content":"public answer"})
        self.assertEqual(usage,{"prompt_tokens":2,"completion_tokens":1})
        self.assertFalse(done)

    def test_sse_filter_drops_reasoning_only_chunks(self):
        chunk={"choices":[{"delta":{"reasoning":"private thought","channel":"analysis"},"finish_reason":None}]}
        output,_,_=filter_sse_frame(["data: "+json.dumps(chunk)])
        self.assertEqual(output,"")


if __name__=="__main__":
    unittest.main()
