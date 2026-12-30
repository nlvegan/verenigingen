#!/usr/bin/env python3
"""
IBAN format validation tests: European formats, edge cases, malicious input, batch speed.
"""

import time

from verenigingen.tests.fixtures.enhanced_test_factory import EnhancedTestCase

import unittest


class TestMollieIBANValidationAndExtraction(EnhancedTestCase):
    """The shared ``validate_iban`` as a yes/no check."""

    def _validate_iban_format(self, iban):
        """Boolean form of ``validate_iban``, which returns a dict (incl. mod-97 checksum)."""
        from verenigingen.utils.validation.iban_validator import validate_iban

        if iban is None:
            return False
        try:
            return bool(validate_iban(iban).get("valid"))
        except Exception:
            return False

    # ============================================================================
    # 1. IBAN Validation Testing
    # ============================================================================
    
    def test_iban_validation_dutch_formats(self):
        """Test IBAN validation with Dutch IBAN formats"""
        valid_dutch_ibans = [
            "NL91ABNA0417164300",
            "NL20INGB0001234567", 
            "NL44RABO0123456789",
            "NL92ASNB0708498176",
            "NL20BUNQ2025588916"
        ]
        
        for iban in valid_dutch_ibans:
            with self.subTest(iban=iban):
                self.assertTrue(
                    self._validate_iban_format(iban),
                    f"Dutch IBAN {iban} should be valid"
                )
    
    def test_iban_validation_european_formats(self):
        """Test IBAN validation with various European IBAN formats"""
        valid_european_ibans = [
            # Germany
            "DE89370400440532013000",
            "DE12500105170648489890",
            # Belgium
            "BE68539007547034",
            "BE62510007547061",
            # France
            "FR1420041010050500013M02606",
            "FR7630006000011234567890189",
            # Spain
            "ES9121000418450200051332",
            # Italy
            "IT60X0542811101000000123456",
            # Austria
            "AT611904300234573201",
            # Luxembourg
            "LU280019400644750000"
        ]
        
        for iban in valid_european_ibans:
            with self.subTest(iban=iban):
                self.assertTrue(
                    self._validate_iban_format(iban),
                    f"European IBAN {iban} should be valid"
                )
    
    def test_iban_validation_with_spaces(self):
        """Test IBAN validation with various spacing formats"""
        base_iban = "NL91ABNA0417164300"
        
        spacing_formats = [
            "NL91ABNA0417164300",          # No spaces
            "NL91 ABNA 0417 1643 00",      # Standard spacing (4-char groups)
            "NL 91 AB NA 04 17 16 43 00",  # 2-char spacing
            "NL91 ABNA0417164300",         # Mixed spacing
            "  NL91ABNA0417164300  "       # Leading/trailing spaces
        ]
        
        for spaced_iban in spacing_formats:
            with self.subTest(spacing=repr(spaced_iban)):
                self.assertTrue(
                    self._validate_iban_format(spaced_iban),
                    f"Spaced IBAN {repr(spaced_iban)} should be valid"
                )
    
    def test_iban_validation_case_handling(self):
        """Test IBAN validation with different case formats"""
        base_iban = "NL91ABNA0417164300"
        
        case_formats = [
            "NL91ABNA0417164300",  # Uppercase
            "nl91abna0417164300",  # Lowercase  
            "Nl91Abna0417164300",  # Mixed case
            "nL91aBNa0417164300"   # Random case
        ]
        
        for case_iban in case_formats:
            with self.subTest(case=case_iban):
                self.assertTrue(
                    self._validate_iban_format(case_iban),
                    f"Case variant {case_iban} should be valid"
                )
    
    def test_iban_validation_invalid_formats(self):
        """Test IBAN validation with invalid formats"""
        invalid_ibans = [
            "",                                          # Empty string
            None,                                        # None value
            "NL91",                                      # Too short
            "NL91ABNA041716430012345678901234567890",    # Too long
            "123456789012345",                           # No country code
            "NLABNA0417164300",                          # Missing check digits
            "NL91ABNA041716430G",                        # Invalid characters
            "XX91ABNA0417164300",                        # Invalid country code
            "NL9AABNA0417164300",                        # Letters in check digits
            "INVALID_IBAN",                              # Completely invalid
            "NL91\nABNA0417164300",                      # Contains newline
            "NL91\tABNA0417164300",                      # Contains tab
            "NL91-ABNA-0417-1643-00-EXTRA"              # Too many segments
        ]
        
        for invalid_iban in invalid_ibans:
            with self.subTest(iban=repr(invalid_iban)):
                self.assertFalse(
                    self._validate_iban_format(invalid_iban),
                    f"Invalid IBAN {repr(invalid_iban)} should be rejected"
                )
    
    def test_iban_validation_performance(self):
        """Test IBAN validation performance with large batches"""
        # Prepare test data
        valid_ibans = [
            "NL91ABNA0417164300", "DE89370400440532013000", "BE68539007547034"
        ] * 200  # 600 valid IBANs
        
        invalid_ibans = [
            "INVALID", "TOO_SHORT", "TOOLONGTOBEVALIDIBAN123456789"
        ] * 200  # 600 invalid IBANs
        
        all_ibans = valid_ibans + invalid_ibans  # 1200 total IBANs
        
        # Time the validation process
        start_time = time.time()
        results = [self._validate_iban_format(iban) for iban in all_ibans]
        end_time = time.time()
        
        # Performance assertions
        total_time = end_time - start_time
        ibans_per_second = len(all_ibans) / total_time
        
        self.assertLess(total_time, 2.0, 
                       f"IBAN validation too slow: {total_time:.2f}s for {len(all_ibans)} IBANs")
        self.assertGreater(ibans_per_second, 500,
                          f"IBAN validation rate too low: {ibans_per_second:.0f} IBANs/second")
        
        # Accuracy assertions
        expected_valid_count = len(valid_ibans)
        actual_valid_count = sum(results)
        self.assertEqual(actual_valid_count, expected_valid_count, 
                        "IBAN validation accuracy failed")
    
    # ============================================================================
    # 2. Security & Input Validation Testing
    # ============================================================================
    
    def test_iban_validation_malicious_input(self):
        """Test IBAN validation handles malicious input safely"""
        malicious_inputs = [
            # SQL injection attempts
            "'; DROP TABLE users; --",
            "' UNION SELECT * FROM tabUser --",
            "NL91' OR '1'='1' --",
            
            # XSS attempts
            "<script>alert('XSS')</script>",
            "<img src=x onerror=alert('XSS')>",
            
            # Command injection attempts
            "; rm -rf /",
            "| cat /etc/passwd",
            
            # Control characters
            "NL91\x00ABNA0417164300",  # Null byte
            "NL91\r\nABNA0417164300",  # CRLF injection
            
            # Extremely long input
            "A" * 10000,
        ]
        
        for malicious_input in malicious_inputs:
            with self.subTest(input_snippet=repr(malicious_input[:30])):
                # Should not raise exceptions or cause security issues
                try:
                    result = self._validate_iban_format(malicious_input)
                    # All malicious inputs should be invalid
                    self.assertFalse(result, f"Malicious input should be rejected: {repr(malicious_input[:30])}")
                except Exception as e:
                    # Should not cause system errors
                    self.fail(f"Malicious input caused exception: {e}")


if __name__ == "__main__":
    # Run the test suite
    unittest.main()
