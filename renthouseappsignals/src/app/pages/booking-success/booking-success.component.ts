// src/app/pages/booking-success/booking-success.component.ts
import { Component, inject, signal, OnInit } from '@angular/core';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { CommonModule } from '@angular/common';
import { HttpClient } from '@angular/common/http';

interface VerifySessionResponse {
  paid: boolean;
  paymentStatus: string | null;
  sessionId: string;
  updatedRows?: number;
}

@Component({
  selector: 'app-booking-success',
  standalone: true,
  imports: [
               RouterLink,
               CommonModule],
  templateUrl: './booking-success.component.html',
  styleUrl: './booking-success.component.css'
})
export class BookingSuccessComponent implements OnInit {

status: 'loading' | 'paid' | 'unpaid' | 'error' = 'loading';
  sessionId: string | null = null;
  paymentStatus: string | null = null;
  errorMessage = '';

  private readonly apiBaseUrl = 'http://localhost:3001';

  constructor(
    private route: ActivatedRoute,
    private http: HttpClient
  ) {}

  ngOnInit(): void {
    this.sessionId = this.route.snapshot.queryParamMap.get('session_id');

    if (!this.sessionId) {
      this.status = 'error';
      this.errorMessage = 'Missing session_id in URL.';
      return;
    }

    this.http
      .get<VerifySessionResponse>(`${this.apiBaseUrl}/api/payments/verify-session`, {
        params: { session_id: this.sessionId },
      })
      .subscribe({
        next: (res) => {
          this.paymentStatus = res.paymentStatus;
          this.status = res.paid ? 'paid' : 'unpaid';
        },
        error: (err) => {
          this.status = 'error';
          this.errorMessage = err?.error?.message || 'Verification request failed.';
        },
      });
  }

}


