/*
Copyright 2023 Google LLC

   Licensed under the Apache License, Version 2.0 (the "License");
   you may not use this file except in compliance with the License.
   You may obtain a copy of the License at

       http://www.apache.org/licenses/LICENSE-2.0

   Unless required by applicable law or agreed to in writing, software
   distributed under the License is distributed on an "AS IS" BASIS,
   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
   See the License for the specific language governing permissions and
   limitations under the License.
*/
package functions;

import static org.junit.Assert.assertEquals;

import com.google.api.client.http.javanet.NetHttpTransport;
import com.google.api.client.json.jackson2.JacksonFactory;
import com.google.api.services.cloudresourcemanager.CloudResourceManager;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.net.InetSocketAddress;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.concurrent.atomic.AtomicInteger;
import org.junit.Test;

/** Exercises the real Resource Manager client against a finite local HTTP fixture. */
public class ListProjectsPaginationTest {
  private static final class PageFixture implements AutoCloseable {
    private final HttpServer server;
    private final AtomicInteger requests = new AtomicInteger();

    PageFixture(String[] expectedTokens, String[] responseBodies) throws IOException {
      server = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
      server.createContext("/", exchange -> {
        int pageIndex = requests.getAndIncrement();
        String query = exchange.getRequestURI().getRawQuery();
        String token = null;
        if (query != null) {
          for (String parameter : query.split("&")) {
            if (parameter.startsWith("pageToken=")) {
              token = parameter.substring("pageToken=".length());
            }
          }
        }
        boolean expected = pageIndex < expectedTokens.length
            && java.util.Objects.equals(expectedTokens[pageIndex], token);
        String body = expected ? responseBodies[pageIndex] : "{\"error\":{\"message\":\"unexpected page\"}}";
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json; charset=utf-8");
        // Fail quickly if a regression requests an earlier page again.
        exchange.sendResponseHeaders(expected ? 200 : 400, bytes.length);
        try (java.io.OutputStream stream = exchange.getResponseBody()) {
          stream.write(bytes);
        }
      });
      server.start();
    }

    CloudResourceManager.Projects.List request() throws IOException {
      return new CloudResourceManager.Builder(
          new NetHttpTransport(), JacksonFactory.getDefaultInstance(), null)
          .setRootUrl("http://127.0.0.1:" + server.getAddress().getPort() + "/")
          .setApplicationName("quota-pagination-test")
          .build().projects().list();
    }

    int requestCount() {
      return requests.get();
    }

    @Override
    public void close() {
      server.stop(0);
    }
  }

  @Test
  public void missingProjectListWithTokenAdvancesToNextPage() throws IOException {
    try (PageFixture fixture = new PageFixture(
        new String[] {null, "next"},
        new String[] {"{\"nextPageToken\":\"next\"}", "{\"projects\":[{\"projectId\":\"b\"}]}"})) {
      assertEquals(Collections.singletonList("b"), ListProjects.getProjectIds(fixture.request()));
      assertEquals(2, fixture.requestCount());
    }
  }

  @Test
  public void emptyMiddlePageDoesNotLoseEarlierOrLaterProjects() throws IOException {
    try (PageFixture fixture = new PageFixture(
        new String[] {null, "middle", "last"},
        new String[] {
          "{\"projects\":[{\"projectId\":\"a\"}],\"nextPageToken\":\"middle\"}",
          "{\"nextPageToken\":\"last\"}",
          "{\"projects\":[{\"projectId\":\"b\"}]}"
        })) {
      assertEquals(Arrays.asList("a", "b"), ListProjects.getProjectIds(fixture.request()));
      assertEquals(3, fixture.requestCount());
    }
  }

  @Test
  public void emptyArrayWithTokenAlsoAdvances() throws IOException {
    try (PageFixture fixture = new PageFixture(
        new String[] {null, "next"},
        new String[] {"{\"projects\":[],\"nextPageToken\":\"next\"}", "{\"projects\":[{\"projectId\":\"b\"}]}"})) {
      assertEquals(Collections.singletonList("b"), ListProjects.getProjectIds(fixture.request()));
      assertEquals(2, fixture.requestCount());
    }
  }

  @Test
  public void missingProjectListWithNoTokenTerminates() throws IOException {
    try (PageFixture fixture = new PageFixture(new String[] {null}, new String[] {"{}"})) {
      assertEquals(Collections.emptyList(), ListProjects.getProjectIds(fixture.request()));
      assertEquals(1, fixture.requestCount());
    }
  }

  @Test
  public void emptyTokenTerminates() throws IOException {
    try (PageFixture fixture = new PageFixture(
        new String[] {null},
        new String[] {"{\"projects\":[{\"projectId\":\"a\"}],\"nextPageToken\":\"\"}"})) {
      assertEquals(Collections.singletonList("a"), ListProjects.getProjectIds(fixture.request()));
      assertEquals(1, fixture.requestCount());
    }
  }
}
