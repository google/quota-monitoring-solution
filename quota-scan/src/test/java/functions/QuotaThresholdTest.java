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
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import org.junit.Test;

public class QuotaThresholdTest {

  @Test
  public void validThresholdsKeepTheirConfiguredValue() {
    assertEquals(80, QuotaThreshold.parse("80"));
    assertEquals(95, QuotaThreshold.parse(" 95 "));
    assertEquals(0, QuotaThreshold.parse("0"));
    assertEquals(80, QuotaThreshold.parse("00080"));
    assertEquals(Integer.MAX_VALUE, QuotaThreshold.parse("2147483647"));
  }

  @Test
  public void invalidThresholdsGiveAnActionableConfigurationError() {
    for (String value : new String[] {null, "", "  ", "80.5", "-1", "+80", "eighty", "2147483648"}) {
      try {
        QuotaThreshold.parse(value);
        fail("Expected invalid threshold to be rejected");
      } catch (IllegalArgumentException e) {
        assertTrue(e.getMessage().contains("THRESHOLD"));
        assertTrue(e.getMessage().contains("Terraform threshold variable"));
      }
    }
  }
}
